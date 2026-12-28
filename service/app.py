#!/usr/bin/env python3
"""bidipoqo api — wake-trigger poc, ec2 home.

same 7 endpoints and semantics as the hub vercel implementation
(api/bidipoqo/*, since removed from the hub), reimplemented in
python/fastapi for the ec2 box. the api is mounted under /bidipoqo
on the general-purpose api router, https://api.casuconsulto.click
(dec 9, 2026 — oz: api.casuconsulto.click routes by what you ask
for; the bidipoqo submission page lives on bidipoqo.casuconsulto.click
instead). caddy strips the /bidipoqo prefix, so the public urls are
https://api.casuconsulto.click/bidipoqo/api/bidipoqo/* and
https://api.casuconsulto.click/bidipoqo/health. the backend routes
below are unchanged; the first /bidipoqo is the router mount, the
/api/bidipoqo is the app's own route prefix.
upstash kv is replaced by a local sqlite db under the service dir.

  POST /api/bidipoqo/auth    — passcode -> session cookie; DELETE logs out
  POST /api/bidipoqo/auth/passkey/login/options|finish — passkey
       sign-in (dec 17, 2026): webauthn assertion -> the identical
       session cookie the passcode mints. rp_id casuconsulto.click,
       exact origin allowlist https://casuconsulto.click +
       https://bidipoqo.casuconsulto.click, so one enrolled passkey
       signs in on the hub page and the submission page both.
  POST /api/bidipoqo/auth/passkey/register/options|finish — passkey
       enrollment, gated by an active ui session at BOTH steps (the
       passcode-minted session is the bootstrap trust root). the
       verifier/registry is service/passkey.py, vendor-adapted from
       casu-mcp's webauthn.py; credentials live in the shared ec2
       registry (PASSKEY_STATE below), partitioned by rp_id. the
       passcode stays as fallback; machine/bridge token paths are
       untouched by all of this.
  POST /api/bidipoqo/submit  — authed. sign a freeform event, queue it
  POST /api/bidipoqo/submit-machine — machine auth (Bearer
       BIDIPOQO_SUBMIT_TOKEN, no session cookie). same signing/storage
       code path as /submit, type hardcoded freeform, text cap 20000.
       both submits accept an optional origin string (declared
       submitter label, e.g. "hardchats", "bidipoqo-page"), validated
       and carried in the signed manifest as manifest.origin so jobs
       can be attributed from the spool/result. self-reported, for
       tracking/debugging, not an auth signal; absent = unknown.
  GET  /api/bidipoqo/payload?id=bp-... — public. the stored payload json
  GET  /api/bidipoqo/status?id=bp-...  — ui session or machine bearer
       (BIDIPOQO_SUBMIT_TOKEN). legacy status pending | ok | needs |
       error, plus chain_state working | waiting-on-needs | done |
       failed and a chain object (see chaining below). the id may be
       the original job id (the chain handle) or any turn's job id.
       the machine form is for programmatic dispatchers that submit
       via /submit-machine and then poll for the result they are
       going to deliver themselves (e.g. the bouncer daemon's /ai).
  GET  /api/bidipoqo/pending — bridge. unclaimed signed events
  GET  /api/bidipoqo/bridge/events — bridge. sse stream: a `pending`
       event carrying the event id whenever a signed event is stored
       (both submit paths), backlog of currently-pending ids on
       connect, heartbeat comment every 15s. push transport phase 1
       (dec 11, 2026): the bridge daemon holds this connection so
       api->spool latency is ~instant; /pending polling stays as the
       reconciliation fallback. alias: GET /bridge/events.
  POST /api/bidipoqo/claim   — bridge. claim an event id
  POST /api/bidipoqo/result  — bridge. push a worker result back
       (re-posts with changed content are accepted and replace the
       stored turn result; the bridge re-posts on hash change)
  POST /api/bidipoqo/chain-turn — bridge. report a chain turn started
       (continuation claimed locally) so /status reads working while
       the turn runs, not waiting-on-needs
  GET  /health               — smoke test

chaining (dec 11, 2026 — oz: chaining belongs in bidipoqo itself, not
bolted on by consumers): every submitted job is turn 1 of a chain
named by its own id. the signed manifest carries manifest.chain
{id, turn, parent_id, turn_cap, started_at, deadline_at} and
manifest.origin. a worker turn returns details.done true +
details.answer (final), or details.done false + details.needs (what
the main agent must do) + details.proof (what to bring back). the
main agent executes the needs block and submits a continuation
through the local connector (--chain <original-id>), which inherits
origin/cap/deadline and carries context by file. consumers stay dumb:
submit, poll /status on the original id, act only on chain_state
done (answer) or failed (error naming the stall). intermediate needs
never reads as completion or failure. turn cap + total deadline are
service config (below), resolved at chain creation and stamped into
the manifest; expiry reads as a failed chain, never a silent hang.
a submit body may request a tighter chain policy
({"chain": {"turn_cap": 3, "deadline_seconds": 600}}) but never a
looser one than service config allows for that origin.

signing is ed25519 over canonical json (json.dumps, sort_keys,
separators (',', ':')), via openssl pkeyutl -sign -rawin — the same
canonical form the harness verifies. the job type is hardcoded
"freeform" in submit; it is never taken from the client.

config (env, or /home/ubuntu/bidipoqo/.env via systemd EnvironmentFile):
  BIDIPOQO_UI_PASSCODE_HASH  — sha256 hex of the ui passcode (required)
  BIDIPOQO_UI_PASSCODE       — plaintext passcode, fallback only
  BIDIPOQO_UI_SECRET         — hmac secret for session cookies
                               (falls back to the passcode hash, then
                               the passcode, same as the vercel _lib.js)
  BIDIPOQO_BRIDGE_TOKEN      — bearer token for the bridge endpoints
                               (required)
  BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS — bridge sse heartbeat cadence
                               (default 15)
  BIDIPOQO_SUBMIT_TOKEN      — bearer token for the machine endpoints
                               (/submit-machine, and /status polling;
                               optional, both 401 for machine callers
                               without it)
  BIDIPOQO_PUBLISHER_PRIVATE_KEY — path to the ed25519 publisher pem
                               (default ./publisher-private.pem, mode 600)
  BIDIPOQO_PUBLIC_BASE       — public base url for payload urls
                               (default https://api.casuconsulto.click/bidipoqo)
  BIDIPOQO_DATA_DIR          — sqlite dir (default ./data)
  PASSKEY_STATE              — passkey credential registry json
                               (default ./data/passkeys.json;
                               production: the shared ec2 registry
                               /home/ubuntu/passkeys/passkeys.json,
                               written by deploy.sh)
  BIDIPOQO_CHAIN_TURN_CAP — default chain turn cap (default 10)
  BIDIPOQO_CHAIN_DEADLINE_SECONDS — default total chain deadline
                               (default 3600)
  BIDIPOQO_CHAIN_ORIGIN_POLICY — json per-origin overrides, e.g.
                               {"hardchats": {"turn_cap": 3,
                               "deadline_seconds": 900}}
  BIDIPOQO_HANDLER_ORIGINS   — json {origin: handler} merged over the
                               built-in routing table, so manifest
                               outputs name ~/hooks/spool/<handler>/out/
                               (phase 2 partition b; mirrors the vm
                               hooks/handlers.json origins)
  BIDIPOQO_DEFAULT_HANDLER   — handler for unrouted origins
                               (default bidipoqo)
  BIDIPOQO_HOST / BIDIPOQO_PORT — bind (default 127.0.0.1:8004;
  caddy terminates tls on public :443 and proxies to :8004 — the
  two ports must differ, see bidipoqo.service)

fails closed at startup: if the passcode hash (or fallback passcode),
the bridge token, or the publisher key is missing/unreadable, it logs
which are missing and exits non-zero. cors allows the consumer
origins in ALLOWED_ORIGINS (hub page, submission page, la.playa +
its preview), with credentials. standing rule (oz, dec 11, 2026):
every project that uses bidipoqo from a browser surface gets its
origin added to ALLOWED_ORIGINS as part of wiring it up.
the session cookie path is /bidipoqo — it must be a prefix of the
public request paths (/bidipoqo/api/bidipoqo/*), or the browser
will not send the cookie back.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.middleware.cors import CORSMiddleware

MAX_TEXT = 2000
MAX_MACHINE_TEXT = 20000
MAX_BODY_BYTES = 256 * 1024
SESSION_TTL_MS = 24 * 60 * 60 * 1000
EVENT_TTL_SECONDS = 3600
SESSION_COOKIE_NAME = "bidipoqo_session"
SESSION_COOKIE_PATH = "/bidipoqo"
ID_RE = re.compile(r"^bp-\d{8}-\d{6}-[0-9a-f]{6}$")
# manifest.origin rule, mirrored in harness.valid_origin: a short
# declared submitter label, never a payload.
ORIGIN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# manifest.chain rule, mirrored in harness.valid_chain.
CHAIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CHAIN_KEYS = {"id", "turn", "parent_id", "turn_cap", "started_at", "deadline_at"}
DEFAULT_CHAIN_TURN_CAP = 10
DEFAULT_CHAIN_DEADLINE_SECONDS = 3600
MAX_CHAIN_TURN_CAP = 1000
MAX_CHAIN_DEADLINE_SECONDS = 86400
# chain state/results outlive the 1h event ttl: retained until the
# chain deadline plus this grace, so a slow chain never reads pending
# because its turn-1 result expired.
CHAIN_RETENTION_GRACE_SECONDS = 3600
# browser consumers, with credentials. standing rule (oz, dec 11,
# 2026): wiring a project up to bidipoqo includes adding its origin
# here (prod + preview) and redeploying.
ALLOWED_ORIGINS = [
    "https://casuconsulto.click",
    "https://bidipoqo.casuconsulto.click",
    "https://tunes.casuconsulto.click",
    "https://tunes.preview.casuconsulto.click",
]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# passkey sign-in: per-host rp (oz dec 22 ruling, audit dec 24).
# hub page rp is apex (it IS the apex host); bidipoqo subdomain
# rp is bidipoqo.casuconsulto.click. enroll per host used.
# origins exact-match only, narrower than ALLOWED_ORIGINS.
PASSKEY_RP_NAME = "bidipoqo"
PASSKEY_SURFACE = "bidipoqo"
PASSKEY_ORIGINS = (
    "https://casuconsulto.click",
    "https://bidipoqo.casuconsulto.click",
)


def passkey_origin(request):
    origin = request.headers.get("origin", "")
    return origin if origin in PASSKEY_ORIGINS else None


def passkey_rp_id(origin):
    return origin.removeprefix("https://")


def env(name, default=""):
    """config is env-only (systemd EnvironmentFile in production); see module docstring."""
    return os.environ.get(name, default)


def public_base():
    """public base url payload urls are built from.

    must be on the trusted domain: the harness rejects any payload_url
    whose host is not, before downloading. the /bidipoqo suffix is the
    api-router mount, so payload urls resolve back to this service.
    """
    return env("BIDIPOQO_PUBLIC_BASE", "https://api.casuconsulto.click/bidipoqo").rstrip("/")


def data_dir():
    """sqlite dir (BIDIPOQO_DATA_DIR or ./data), created on demand."""
    d = env("BIDIPOQO_DATA_DIR", os.path.join(BASE_DIR, "data"))
    os.makedirs(d, exist_ok=True)
    return d


def db_path():
    """sqlite file holding payloads/events/results/pending/claimed."""
    return os.path.join(data_dir(), "bidipoqo.db")


def session_secret():
    """hmac secret for session cookies, with the legacy fallback chain.

    BIDIPOQO_UI_SECRET, then the passcode hash, then the passcode --
    mirrors the old vercel _lib.js so existing sessions/config keep
    working. empty means no session can verify (fail closed).
    """
    return (
        env("BIDIPOQO_UI_SECRET")
        or env("BIDIPOQO_UI_PASSCODE_HASH")
        or env("BIDIPOQO_UI_PASSCODE")
    )


def canonical_json(obj):
    """canonical json string the event signature covers.

    must stay byte-identical to harness.canonical_json (sorted keys,
    tight separators) or the harness will reject every event this
    service signs.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def iso_utc(dt):
    """event timestamp format: iso 8601 utc, second precision, Z suffix."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def new_event_id(now):
    """bp-YYYYMMDD-HHMMSS-<6 hex> id, same shape the connector mints.

    the shared format is load-bearing: bridge/connector results are
    stored by id, and ID_RE validation on the api accepts both origins.
    """
    stamp = now.strftime("%Y%m%d-%H%M%S")
    return "bp-%s-%s" % (stamp, uuid.uuid4().hex[:6])


def clean_text(text, max_chars=MAX_TEXT):
    """validate submit text: string, control chars stripped, non-empty, capped.

    returns the cleaned text or None (caller answers 400). the cap is a
    parameter because web submits (2000) and machine submits (20000)
    deliberately differ; the text becomes the freeform payload message
    verbatim, so nothing else is normalised away.
    """
    if not isinstance(text, str):
        return None
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
    if not t or len(t) > max_chars:
        return None
    return t


def clean_origin(value):
    """validate a declared submit origin.

    returns the origin string, None when absent (field omitted or
    null -- the job's origin reads as unknown, existing clients keep
    working), or False when present but malformed (caller answers
    400). origin is self-reported by the submitter and lands in the
    signed manifest, so it is attributable after signing but proves
    nothing about who really sent it: tracking, not auth. rejected
    rather than sanitised, so attribution is never silently mangled.
    rule mirrors harness.valid_origin.
    """
    if value is None:
        return None
    if isinstance(value, str) and ORIGIN_RE.match(value):
        return value
    return False


# handler routing (phase 2 partition b, dec 28, 2026): the spool is
# per-handler, ~/hooks/spool/<handler>/out/<id>.json, and the signed
# manifest outputs name the handler dir the bridge will route the
# job into. origin -> handler mirrors hooks/handlers.json on the vm
# (specific origin wins, "*" default); the service cannot read that
# registry from ec2, so the table lives here as config:
# BIDIPOQO_HANDLER_ORIGINS json {origin: handler} merges over these
# defaults, BIDIPOQO_DEFAULT_HANDLER renames the default.
DEFAULT_HANDLER = "bidipoqo"
DEFAULT_HANDLER_ORIGINS = {
    "bownser-mention": "bownser-mention",
    "pair-terminal": "pair-terminal",
}
HANDLER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def handler_for_origin(origin):
    """handler whose spool dir a job with this origin routes into."""
    table = dict(DEFAULT_HANDLER_ORIGINS)
    raw = env("BIDIPOQO_HANDLER_ORIGINS")
    if raw:
        try:
            extra = json.loads(raw)
        except Exception:
            extra = None
        if isinstance(extra, dict):
            for key, value in extra.items():
                if isinstance(key, str) and isinstance(value, str) \
                        and HANDLER_RE.match(value):
                    table[key] = value
    handler = table.get(origin) if origin else None
    if handler and HANDLER_RE.match(handler):
        return handler
    default = env("BIDIPOQO_DEFAULT_HANDLER", DEFAULT_HANDLER)
    return default if HANDLER_RE.match(default) else DEFAULT_HANDLER


def valid_chain(value):
    """true iff value is a well-formed manifest.chain object.

    mirrors harness.valid_chain: required id + turn (int >= 1),
    optional parent_id / turn_cap / started_at / deadline_at, no
    unknown keys (linkage metadata, not a payload channel).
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
                            or not 1 <= cap <= MAX_CHAIN_TURN_CAP):
        return False
    for field in ("started_at", "deadline_at"):
        stamp = value.get(field)
        if stamp is not None:
            if not isinstance(stamp, str) or parse_iso_epoch(stamp) is None:
                return False
    return True


def parse_iso_epoch(stamp):
    """iso 8601 utc stamp -> epoch seconds, or None when unparseable."""
    try:
        text = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        return int(datetime.fromisoformat(text).timestamp())
    except Exception:
        return None


def _policy_int(value, default, maximum):
    """config int with fallback: malformed config never widens policy."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < 1:
        return default
    return min(number, maximum)


def chain_policy(origin, requested=None):
    """resolve {turn_cap, deadline_seconds} for a new chain.

    service config is the ceiling: BIDIPOQO_CHAIN_TURN_CAP /
    BIDIPOQO_CHAIN_DEADLINE_SECONDS defaults, narrowed per origin by
    BIDIPOQO_CHAIN_ORIGIN_POLICY json. a submit may request a tighter
    policy ({"chain": {...}} in the body) but never a looser one --
    consumers can bound their own chains, they cannot extend them
    past what the service allows. returns the policy dict, or False
    when the request is malformed (caller answers 400).
    """
    cap = _policy_int(env("BIDIPOQO_CHAIN_TURN_CAP"),
                      DEFAULT_CHAIN_TURN_CAP, MAX_CHAIN_TURN_CAP)
    deadline = _policy_int(env("BIDIPOQO_CHAIN_DEADLINE_SECONDS"),
                           DEFAULT_CHAIN_DEADLINE_SECONDS,
                           MAX_CHAIN_DEADLINE_SECONDS)
    try:
        overrides = json.loads(env("BIDIPOQO_CHAIN_ORIGIN_POLICY") or "{}")
    except Exception:
        overrides = {}
    if isinstance(overrides, dict) and isinstance(overrides.get(origin), dict):
        own = overrides[origin]
        if "turn_cap" in own:
            cap = min(cap, _policy_int(own["turn_cap"], cap, MAX_CHAIN_TURN_CAP))
        if "deadline_seconds" in own:
            deadline = min(deadline, _policy_int(
                own["deadline_seconds"], deadline, MAX_CHAIN_DEADLINE_SECONDS))
    if requested is not None:
        if not isinstance(requested, dict) or not set(requested) <= {
                "turn_cap", "deadline_seconds"}:
            return False
        for field, ceiling in (("turn_cap", cap), ("deadline_seconds", deadline)):
            if field in requested:
                value = requested[field]
                if (not isinstance(value, int) or isinstance(value, bool)
                        or value < 1 or value > ceiling):
                    return False
        cap = requested.get("turn_cap", cap)
        deadline = requested.get("deadline_seconds", deadline)
    return {"turn_cap": cap, "deadline_seconds": deadline}


def timing_safe_equal(a, b):
    """constant-time compare for tokens/hashes; never == on secrets."""
    return hmac.compare_digest(str(a), str(b))


# ------------------------------------------------------------------ store

def db():
    """open the sqlite store, creating tables if absent.

    payloads/events/results are ttl'd key-value rows; pending/claimed
    are id sets tracking the bridge handoff (an event is pending until
    the bridge claims it into the vm spool); chains/chain_turns hold
    multi-turn linkage for status aggregation (one row per chain, one
    per turn job, retained past the event ttl until deadline+grace).
    schema is created inline on every open -- there is no migration
    step, and the store is a queue with a ttl, not an archive.
    """
    conn = sqlite3.connect(db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS payloads"
        " (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events"
        " (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS results"
        " (id TEXT PRIMARY KEY, body TEXT NOT NULL, expires_at INTEGER NOT NULL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE IF NOT EXISTS claimed (id TEXT PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chains"
        " (chain_id TEXT PRIMARY KEY, origin TEXT, turn_cap INTEGER,"
        "  started_at INTEGER, deadline_at INTEGER,"
        "  updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chain_turns"
        " (job_id TEXT PRIMARY KEY, chain_id TEXT NOT NULL,"
        "  turn INTEGER NOT NULL, result TEXT,"
        "  updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL)"
    )
    conn.commit()
    return conn


def prune(conn):
    """delete expired payload/event/result rows.

    expiry mirrors the signed event ttl: once an event expires the
    harness would reject it anyway, so its payload/result rows are dead
    weight. called opportunistically on reads and at startup.
    """
    now = int(time.time())
    for table in ("payloads", "events", "results", "chains", "chain_turns"):
        conn.execute("DELETE FROM %s WHERE expires_at <= ?" % table, (now,))
    conn.commit()


def kv_get(conn, table, key):
    """ttl-aware read: prune first, so an expired row reads as missing."""
    prune(conn)
    row = conn.execute(
        "SELECT body FROM %s WHERE id = ?" % table, (key,)
    ).fetchone()
    return row[0] if row else None


def kv_set(conn, table, key, body, ttl=EVENT_TTL_SECONDS):
    """insert-or-replace a row with an expiry ttl seconds out (default: event ttl)."""
    expires = int(time.time()) + ttl
    conn.execute(
        "INSERT OR REPLACE INTO %s (id, body, expires_at) VALUES (?, ?, ?)"
        % table,
        (key, body, expires),
    )
    conn.commit()


# ------------------------------------------------------------------ chains

def _chain_expiry(deadline_epoch):
    """retention horizon for chain rows: deadline + grace, at least a day."""
    base = deadline_epoch or int(time.time())
    return max(base + CHAIN_RETENTION_GRACE_SECONDS,
               int(time.time()) + 86400)


def record_chain(conn, chain, origin=None):
    """upsert the chain row from manifest.chain-shaped metadata.

    called at chain creation (store_event), on every bridge result
    post, and on chain-turn reports, so the row exists whichever side
    of the bridge learns about the chain first. known fields are
    never overwritten with nulls: policy is resolved once at creation
    and later turns only confirm it.
    """
    if not valid_chain(chain):
        return
    now = int(time.time())
    started = parse_iso_epoch(chain.get("started_at") or "")
    deadline = parse_iso_epoch(chain.get("deadline_at") or "")
    row = conn.execute(
        "SELECT origin, turn_cap, started_at, deadline_at FROM chains"
        " WHERE chain_id = ?", (chain["id"],)).fetchone()
    if row:
        origin = origin or row[0]
        cap = chain.get("turn_cap") or row[1]
        started = started or row[2]
        deadline = deadline or row[3]
    else:
        cap = chain.get("turn_cap")
    conn.execute(
        "INSERT OR REPLACE INTO chains"
        " (chain_id, origin, turn_cap, started_at, deadline_at,"
        "  updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (chain["id"], origin, cap, started, deadline, now,
         _chain_expiry(deadline)))
    conn.commit()


def record_chain_turn(conn, job_id, chain, origin=None, result=None):
    """upsert one turn row; result None means the turn is still working.

    the bridge reports a turn started (chain-turn endpoint) and later
    posts its result; both land here keyed by job id, so a re-posted
    (hash-changed) result replaces the stored turn instead of being
    dropped -- that is the bridge exactly-once fix on this side.
    """
    if not valid_chain(chain):
        chain = {"id": job_id, "turn": 1}
    record_chain(conn, chain, origin=origin)
    deadline = parse_iso_epoch(chain.get("deadline_at") or "")
    now = int(time.time())
    existing = conn.execute(
        "SELECT result FROM chain_turns WHERE job_id = ?",
        (job_id,)).fetchone()
    body = json.dumps(result) if result is not None else (
        existing[0] if existing else None)
    conn.execute(
        "INSERT OR REPLACE INTO chain_turns"
        " (job_id, chain_id, turn, result, updated_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (job_id, chain["id"], chain["turn"], body, now,
         _chain_expiry(deadline)))
    conn.commit()


def _turn_details(result):
    """result details dict, {} when absent/malformed (never raises)."""
    if isinstance(result, dict) and isinstance(result.get("details"), dict):
        return result["details"]
    return {}


def aggregate_chain(chain_row, turns, now=None):
    """chain state from its row + turn rows. pure; the /status core.

    chain_row: (chain_id, origin, turn_cap, started_at, deadline_at)
    or None. turns: [(job_id, turn, result_dict_or_None, updated_at)].
    returns {state, turn, answer, needs, proof, error, result} where
    state is working | waiting-on-needs | done | failed.

    terminal arbitration: the earliest done turn wins and later turns
    never flap the final answer (parallel retries cannot rewrite a
    finished chain). cap/deadline failure is derived, not stored, so
    a done result that lands late still completes the chain -- the
    work did finish. intermediate needs is waiting-on-needs, never
    completion or failure, until cap/deadline says otherwise.
    """
    now = int(time.time()) if now is None else now
    cap = chain_row[2] if chain_row else None
    deadline = chain_row[4] if chain_row else None
    ordered = sorted(turns, key=lambda t: (t[1], t[3]))
    out = {"state": "working", "turn": ordered[-1][1] if ordered else 1,
           "answer": None, "needs": None, "proof": None, "error": None,
           "result": None}
    # earliest done wins (details.done true, or a legacy ok result
    # with no done flag -- single-turn jobs from before the contract)
    for job_id, turn, result, _updated in ordered:
        if not isinstance(result, dict) or result.get("status") != "ok":
            continue
        details = _turn_details(result)
        if details.get("done") is True or "done" not in details:
            out.update(state="done", turn=turn, result=result,
                       answer=details.get("answer", result.get("summary")))
            return out
    if not ordered:
        if deadline and now > deadline:
            out.update(state="failed",
                       error="chain deadline exceeded waiting for turn 1 result")
        return out
    job_id, turn, result, _updated = ordered[-1]
    # result is the latest turn result on file: while a continuation
    # works that is the previous needs turn, so legacy pollers see the
    # turn trail and keep polling instead of a bare pending.
    out["result"] = next((r for _j, _t, r, _u in reversed(ordered)
                          if r is not None), None)
    if result is None:
        # turn reported started, no result yet
        if deadline and now > deadline:
            out.update(state="failed",
                       error="chain deadline exceeded while turn %d was working" % turn)
        return out
    if isinstance(result, dict) and result.get("status") == "error":
        out.update(state="failed",
                   error=result.get("summary") or "turn %d failed" % turn)
        return out
    details = _turn_details(result)
    if details.get("done") is False:
        out.update(needs=details.get("needs"), proof=details.get("proof"))
        if cap and turn >= cap:
            out.update(state="failed",
                       error="chain turn cap %d reached at turn %d; "
                             "stalled on needs" % (cap, turn))
        elif deadline and now > deadline:
            out.update(state="failed",
                       error="chain deadline exceeded at turn %d; "
                             "stalled on needs" % turn)
        else:
            out["state"] = "waiting-on-needs"
        return out
    # ok result without a done flag was handled as done above; any
    # other shape is treated as still working rather than final.
    return out


def chain_view(conn, event_id):
    """aggregate view for /status, or None when the id is unknown.

    the id may be the chain id (original job) or any turn's job id:
    consumers poll the original, the main agent may check a turn.
    """
    prune(conn)
    row = conn.execute(
        "SELECT chain_id, origin, turn_cap, started_at, deadline_at"
        " FROM chains WHERE chain_id = ?", (event_id,)).fetchone()
    chain_id = event_id
    if not row:
        turn_row = conn.execute(
            "SELECT chain_id FROM chain_turns WHERE job_id = ?",
            (event_id,)).fetchone()
        if turn_row:
            chain_id = turn_row[0]
            row = conn.execute(
                "SELECT chain_id, origin, turn_cap, started_at, deadline_at"
                " FROM chains WHERE chain_id = ?", (chain_id,)).fetchone()
    turns = []
    for job_id, turn, body, updated in conn.execute(
            "SELECT job_id, turn, result, updated_at FROM chain_turns"
            " WHERE chain_id = ?", (chain_id,)).fetchall():
        result = None
        if body:
            try:
                result = json.loads(body)
            except Exception:
                result = {"raw": body}
        turns.append((job_id, turn, result, updated))
    if not row and not turns:
        return None
    agg = aggregate_chain(row, turns)
    origin = row[1] if row else None
    if not origin and agg["result"]:
        origin = _turn_details(agg["result"]).get("origin")
    chain = {
        "id": chain_id,
        "origin": origin or "unknown",
        "turn": agg["turn"],
        "turn_cap": row[2] if row else None,
        "deadline_at": (iso_utc(datetime.fromtimestamp(row[4], tz=timezone.utc))
                        if row and row[4] else None),
        "state": agg["state"],
    }
    return {"chain": chain, "state": agg["state"], "answer": agg["answer"],
            "needs": agg["needs"], "proof": agg["proof"],
            "error": agg["error"], "result": agg["result"]}


# ------------------------------------------------------------------- auth

def sign_session(exp_ms):
    """mint a session token: base64url {v, exp} payload + hmac-sha256 sig.

    stateless by design -- verification needs only the secret, no
    session table. exp is epoch milliseconds.
    """
    payload = base64.urlsafe_b64encode(
        json.dumps({"v": 1, "exp": exp_ms}, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")
    sig = hmac.new(
        session_secret().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).digest()
    return "%s.%s" % (payload, base64.urlsafe_b64encode(sig).decode("ascii").rstrip("="))


def verify_session(token):
    """true iff the token's hmac checks out and it has not expired.

    any malformation is False, never an exception: this sits on the
    auth path of every ui request.
    """
    secret = session_secret()
    if not token or not secret:
        return False
    try:
        payload, sig = str(token).split(".", 1)
    except ValueError:
        return False
    want = hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).digest()
    want_b64 = base64.urlsafe_b64encode(want).decode("ascii").rstrip("=")
    if not timing_safe_equal(sig, want_b64):
        return False
    try:
        pad = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + pad).decode("utf-8"))
        return data.get("v") == 1 and isinstance(data.get("exp"), int) and data["exp"] > int(time.time() * 1000)
    except Exception:
        return False


def authed_ui(request):
    """ui auth: session cookie, or the same token as a Bearer header.

    the bearer form exists for non-browser callers holding a session
    token; both forms verify identically.
    """
    token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if verify_session(token):
        return True
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer ") and verify_session(auth[7:].strip()):
        return True
    return False


def authed_bridge(request):
    """bridge auth: Bearer BIDIPOQO_BRIDGE_TOKEN, read per request.

    guards pending/claim/result -- the endpoints that move signed
    events and results between this box and the vm spool. no token
    configured means nobody is authed (fail closed).
    """
    token = env("BIDIPOQO_BRIDGE_TOKEN")
    if not token:
        return False
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return False
    return timing_safe_equal(auth[7:].strip(), token)


def authed_machine(request):
    # machine endpoints only: bearer token from env, read per request.
    # no session cookie is accepted here.
    """machine auth: Bearer BIDIPOQO_SUBMIT_TOKEN only.

    deliberately separate from ui and bridge auth, and no session
    cookie is accepted on this path. guards /submit-machine and,
    alongside ui auth, /status: a dispatcher that queues a job with
    this token may poll that job's result so it can deliver the
    answer itself. a leaked token can therefore queue freeform jobs
    and read job results by id, but still cannot claim events or
    push results (bridge auth).
    """
    token = env("BIDIPOQO_SUBMIT_TOKEN")
    if not token:
        return False
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return False
    return timing_safe_equal(auth[7:].strip(), token)


def passcode_matches(passcode):
    """check a ui passcode against the configured sha256 hash.

    plaintext BIDIPOQO_UI_PASSCODE is a fallback only, for setups that
    have not hashed yet. comparisons are constant-time.
    """
    if not isinstance(passcode, str) or not passcode:
        return False
    h = env("BIDIPOQO_UI_PASSCODE_HASH")
    if h:
        digest = hashlib.sha256(passcode.encode("utf-8")).hexdigest()
        return timing_safe_equal(digest, h.lower())
    plain = env("BIDIPOQO_UI_PASSCODE")
    if not plain:
        return False
    return timing_safe_equal(passcode, plain)


def is_https(request):
    """https as seen by the client: caddy terminates tls, so trust x-forwarded-proto."""
    return request.headers.get("x-forwarded-proto", "") == "https" or request.url.scheme == "https"


def session_cookie_value(request, token, max_age):
    """Set-Cookie value for the session token.

    HttpOnly + SameSite=Strict always; Secure only when the request
    arrived over https (so local http testing still works). Path is
    SESSION_COOKIE_PATH (/bidipoqo): it must prefix the public request
    paths or the browser will not send the cookie back.
    """
    secure = "; Secure" if is_https(request) else ""
    return (
        "%s=%s; HttpOnly; SameSite=Strict; Path=%s; Max-Age=%d%s"
        % (SESSION_COOKIE_NAME, token, SESSION_COOKIE_PATH, max_age, secure)
    )


def session_response(request):
    """200 {ok, exp} + a fresh session cookie. the one minting path:
    passcode login and passkey login both answer through here, so
    the cookie (name, Path=/bidipoqo, 24h, HttpOnly, SameSite=Strict,
    Secure on https) is identical whichever proof was presented."""
    exp = int(time.time() * 1000) + SESSION_TTL_MS
    token = sign_session(exp)
    response = JSONResponse(status_code=200, content={"ok": True, "exp": exp})
    response.headers["Set-Cookie"] = session_cookie_value(
        request, token, SESSION_TTL_MS // 1000
    )
    return response


# ------------------------------------------------------------------ passkey
#
# passkey sign-in + enrollment (dec 17, 2026). the verifier and
# credential registry live in service/passkey.py (vendor-adapted
# from casu-mcp's webauthn.py — see its header for provenance and
# the exact adaptations). this layer owns only the surface rules:
# enrollment gated by an active ui session at both steps, login
# mints the identical session cookie as the passcode, verification
# failures are a generic 401 (no oracle about which check failed),
# a corrupt registry is 503 fail-closed, options endpoints are
# rate-damped per client. the passcode path and the machine/bridge
# token paths do not pass through here at all.
#
# passkey.py is imported lazily: it needs cryptography, which lives
# in the ec2 venv (requirements.txt), not everywhere app.py is
# imported (the vm test suite stubs fastapi and runs on system
# python). a missing/broken cryptography therefore degrades to
# passkey endpoints answering 503 while passcode login keeps
# working, instead of taking the whole service down at import.

_passkey_module = None


def passkey_module():
    """import service/passkey.py once; None when unavailable."""
    global _passkey_module
    if _passkey_module is None:
        try:
            if BASE_DIR not in sys.path:
                sys.path.insert(0, BASE_DIR)
            import passkey

            _passkey_module = passkey
        except Exception:
            return None
    return _passkey_module


def client_ip(request):
    """client ip for rate damping. behind caddy: the rightmost
    X-Forwarded-For entry is the client as caddy saw it (same
    reading as casu-mcp's deck_cards). damping is abuse control,
    not an auth signal."""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[-1].strip()
    client = getattr(request, "client", None)
    return client.host if client else "unknown"


# ------------------------------------------------------------------ signing

def publisher_key_path():
    """ed25519 publisher private key path (env override, else beside app.py)."""
    return env(
        "BIDIPOQO_PUBLISHER_PRIVATE_KEY",
        os.path.join(BASE_DIR, "publisher-private.pem"),
    )


def sign_event(fields):
    # mirror harness.run_openssl_sign exactly: pkeyutl needs a file
    # with a known size (-in), it cannot sign from stdin.
    """sign event fields with the publisher key; return base64 signature.

    the signed freeform loop in one function: this service is a
    publisher, so it holds a private key and signs exactly what the
    harness verifies -- canonical json of {id, type, timestamp,
    expires_at, manifest, payload_url}, openssl pkeyutl -rawin. the
    payload content is not signed; it is trusted by being served from
    this trusted-domain host. raises RuntimeError on openssl failure
    (callers answer 503 and queue nothing).
    """
    import tempfile

    data = canonical_json(fields).encode("utf-8")
    with tempfile.NamedTemporaryFile(delete=False) as msg_f:
        msg_f.write(data)
        msg_path = msg_f.name
    sig_path = msg_path + ".sig"
    try:
        result = subprocess.run(
            ["openssl", "pkeyutl", "-sign", "-inkey", publisher_key_path(),
             "-rawin", "-in", msg_path, "-out", sig_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            raise RuntimeError("openssl sign failed: %s" % result.stderr.strip())
        with open(sig_path, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    finally:
        for p in (msg_path, sig_path):
            try:
                os.unlink(p)
            except OSError:
                pass


# ---------------------------------------------------------------------- app

app = FastAPI(title="bidipoqo api", docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


class NoStoreMiddleware:
    """pure-asgi middleware: Cache-Control no-store on every response.

    payloads, statuses and pending events are per-job state; a cached
    copy would hand a poller a stale pending/result or replay a claimed
    event. pure asgi (not BaseHTTPMiddleware) so the bridge sse stream
    flushes chunk by chunk instead of being buffered by the middleware
    layer -- push transport phase 1 depends on that.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        """stamp no-store onto the response-start message, pass the rest through."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_no_store(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", [])
                           if k.lower() != b"cache-control"]
                headers.append((b"cache-control", b"no-store"))
                message = dict(message, headers=headers)
            await send(message)

        await self.app(scope, receive, send_with_no_store)


app.add_middleware(NoStoreMiddleware)

# ------------------------------------------------------- bridge push (sse)
#
# push transport phase 1 (dec 11, 2026): the bridge daemon holds
# GET /api/bidipoqo/bridge/events open and this process fans each
# newly-stored event id out to every subscriber queue. push replaces
# waiting, not state: sqlite pending/claimed stays the source of
# truth, the daemon refetches /pending on (re)connect, and the old
# sync poll remains as reconciliation. a missed push therefore
# degrades to slower, never stuck.
#
# single-process assumption: subscribers live in this process's
# memory and store_event notifies from the event-loop thread (the
# submit handlers call it inline). the service runs one uvicorn
# worker (bidipoqo.service); a second worker would need the fan-out
# moved into sqlite polling or a broker, which is exactly the
# complexity push exists to avoid at this scale.
_bridge_subscribers = set()


def notify_pending(event_id):
    """fan a newly-stored event id out to bridge sse subscribers.

    called by store_event after the event is committed, so a
    subscriber that reacts by fetching /pending always sees it.
    queues are unbounded and put_nowait never blocks the submit
    path; a dead subscriber is dropped here and its stream
    generator cleans up on disconnect.
    """
    for queue in list(_bridge_subscribers):
        try:
            queue.put_nowait(event_id)
        except Exception:
            _bridge_subscribers.discard(queue)


def _pending_event_ids():
    """ids currently pending and unclaimed, oldest state first.

    same set /pending offers, ids only: the sse backlog on connect,
    so an event stored while the daemon was disconnected is pushed
    the moment it reconnects (the daemon also refetches /pending;
    dedupe makes the overlap harmless).
    """
    conn = db()
    prune(conn)
    claimed = {row[0] for row in conn.execute("SELECT id FROM claimed").fetchall()}
    ids = []
    for (event_id,) in conn.execute("SELECT id FROM pending").fetchall():
        if event_id in claimed:
            continue
        if kv_get(conn, "events", event_id):
            ids.append(event_id)
    conn.close()
    return ids


def _bridge_heartbeat_seconds():
    """sse heartbeat cadence: BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS, default 15.

    the heartbeat comment keeps caddy/uvicorn from idling the
    connection out and lets the daemon watchdog (45s of silence =
    reconnect) tell a dead connection from a quiet one.
    """
    try:
        value = float(env("BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS") or 15)
    except (TypeError, ValueError):
        return 15.0
    return value if value > 0 else 15.0


def _sse_pending(event_id):
    """one sse `pending` frame carrying the event id as json data."""
    return "event: pending\ndata: %s\n\n" % json.dumps({"id": event_id})


async def _bridge_event_stream(request):
    """sse generator: connected comment, pending backlog, live pending
    events, heartbeat comments between. unregisters on disconnect.

    multiple subscribers are fine (each gets its own queue and the
    full fan-out); in practice there is one bridge daemon. client
    disconnect surfaces as task cancellation or is_disconnected,
    either way the finally drops the queue so notify_pending never
    accumulates dead subscribers.
    """
    queue = asyncio.Queue()
    _bridge_subscribers.add(queue)
    heartbeat = _bridge_heartbeat_seconds()
    try:
        yield ": connected\n\n"
        for event_id in _pending_event_ids():
            yield _sse_pending(event_id)
        while True:
            if await request.is_disconnected():
                break
            try:
                event_id = await asyncio.wait_for(queue.get(), timeout=heartbeat)
                yield _sse_pending(event_id)
            except asyncio.TimeoutError:
                yield ": heartbeat\n\n"
    finally:
        _bridge_subscribers.discard(queue)


def err(status, message):
    """uniform error body {ok: false, error}; every endpoint fails in this shape."""
    return JSONResponse(status_code=status, content={"ok": False, "error": message})


def ok(content):
    """uniform success body {ok: true, ...}; the bridge checks body.ok, not just status."""
    return JSONResponse(status_code=200, content={"ok": True, **content})


async def read_json(request):
    """read a json request body, capped at MAX_BODY_BYTES.

    raises ValueError on an oversized body and json errors on malformed
    input; endpoints translate both to 400. empty body reads as {}.
    """
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("body too large")
    if not raw:
        return {}
    return json.loads(raw.decode("utf-8"))


def valid_id(id_value):
    """true iff the value is a well-formed bp- event id (see new_event_id)."""
    return isinstance(id_value, str) and bool(ID_RE.match(id_value))


@app.get("/health")
async def health():
    """GET /health -- unauthed smoke test for deploys and the bridge-less checks."""
    return {"ok": True, "service": "bidipoqo"}


@app.get("/")
async def root():
    # reachable publicly as /bidipoqo/ (caddy strips the prefix):
    # a bare visit shows the service instead of a bare Not Found.
    """GET / -- bare-visit identity response; the submission page is served elsewhere."""
    return {"ok": True, "service": "bidipoqo"}


@app.api_route("/api/bidipoqo/auth", methods=["POST", "DELETE"])
async def auth(request: Request):
    """POST /api/bidipoqo/auth: passcode -> session cookie. DELETE: log out.

    login answers {ok, exp} and sets the cookie; a wrong passcode is a
    flat 401 with no hint about which part failed. logout clears the
    cookie (Max-Age=0) and needs no auth -- clearing a cookie is safe
    for anyone to ask.
    """
    if request.method == "DELETE":
        response = JSONResponse(status_code=200, content={"ok": True})
        response.headers["Set-Cookie"] = session_cookie_value(request, "", 0)
        return response
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    if not passcode_matches(body.get("passcode")):
        return err(401, "unauthorized")
    return session_response(request)


@app.post("/api/bidipoqo/auth/passkey/login/options")
async def passkey_login_options(request: Request):
    """POST .../auth/passkey/login/options: webauthn request options.

    unauthenticated (it is the sign-in door), rate-damped per
    client. answers {ok, enrolled, publicKey} — enrolled tells the
    page whether any credential exists yet, so it can say "enroll
    one first" instead of opening an empty ceremony. the challenge
    is single-use, 180s, bound to rp/purpose/surface in passkey.py.
    a corrupt registry is 503, never an empty allowCredentials
    that would read as "no passkeys enrolled".
    """
    passkey = passkey_module()
    if passkey is None:
        return err(503, "passkey unavailable")
    if passkey.options_rate_limited(client_ip(request)):
        return err(429, "too many attempts — wait a bit")
    origin = passkey_origin(request)
    if origin is None:
        return err(403, "origin not allowed")
    try:
        rp_id = passkey_rp_id(origin)
        options = passkey.request_options(rp_id, PASSKEY_SURFACE)
        enrolled = passkey.enrolled_count(rp_id) > 0
    except passkey.RegistryError:
        return err(503, "passkey registry unavailable")
    return ok({"enrolled": enrolled, "publicKey": options})


@app.post("/api/bidipoqo/auth/passkey/login/finish")
async def passkey_login_finish(request: Request):
    """POST .../auth/passkey/login/finish {credential}: assertion ->
    the identical session cookie the passcode mints (session_response).

    any verification failure — wrong origin, missing user
    verification, replayed/expired challenge, signCount clone,
    unenrolled credential — is the same generic 401 the passcode
    path answers, with no detail about which check failed.
    """
    passkey = passkey_module()
    if passkey is None:
        return err(503, "passkey unavailable")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    try:
        origin = passkey_origin(request)
        if origin is None:
            return err(401, "unauthorized")
        passkey.finish_login(
            passkey_rp_id(origin), (origin,), PASSKEY_SURFACE,
            body.get("credential"))
    except passkey.RegistryError:
        return err(503, "passkey registry unavailable")
    except passkey.WebAuthnError:
        return err(401, "unauthorized")
    return session_response(request)


@app.post("/api/bidipoqo/auth/passkey/register/options")
async def passkey_register_options(request: Request):
    """POST .../auth/passkey/register/options: creation options.

    gated by an active ui session (cookie or session bearer, same
    authed_ui as submit): whoever holds a session — minted by the
    passcode, or by an already-enrolled passkey — may enroll
    another. rate-damped like login options.
    """
    if not authed_ui(request):
        return err(401, "unauthorized")
    passkey = passkey_module()
    if passkey is None:
        return err(503, "passkey unavailable")
    if passkey.options_rate_limited(client_ip(request)):
        return err(429, "too many attempts — wait a bit")
    try:
        origin = passkey_origin(request)
        if origin is None:
            return err(403, "origin not allowed")
        options = passkey.creation_options(
            passkey_rp_id(origin), PASSKEY_RP_NAME, PASSKEY_SURFACE)
    except passkey.RegistryError:
        return err(503, "passkey registry unavailable")
    return ok({"publicKey": options})


@app.post("/api/bidipoqo/auth/passkey/register/finish")
async def passkey_register_finish(request: Request):
    """POST .../auth/passkey/register/finish {credential}: enroll.

    gated by an active ui session again — both steps, not just
    options: a challenge issued while a session was live must not
    become enrollable after it ends, and the gate runs before the
    body is read so an unauthed attempt does not consume the
    challenge. verification failures are the generic 401.
    """
    if not authed_ui(request):
        return err(401, "unauthorized")
    passkey = passkey_module()
    if passkey is None:
        return err(503, "passkey unavailable")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    try:
        origin = passkey_origin(request)
        if origin is None:
            return err(401, "unauthorized")
        record = passkey.finish_enrollment(
            passkey_rp_id(origin), (origin,), PASSKEY_SURFACE,
            body.get("credential"))
    except passkey.RegistryError:
        return err(503, "passkey registry unavailable")
    except passkey.WebAuthnError:
        return err(401, "unauthorized")
    return ok({"enrolled": True, "credential_id": record["credential_id"]})


@app.post("/api/bidipoqo/submit")
async def submit(request: Request):
    """POST /api/bidipoqo/submit -- ui-authed freeform submit.

    body {text, origin?} (text max 2000 chars). the job type is
    hardcoded freeform in store_event and never taken from the client:
    the web form is an idea/instruction inbox for the agent worker, not
    a general job api. origin is an optional declared submitter label
    (see clean_origin) carried in the signed manifest.
    answers {ok, id}; poll /status with that id.
    """
    if not authed_ui(request):
        return err(401, "unauthorized")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    text = clean_text(body.get("text"))
    if text is None:
        return err(400, "text is required, max 2000 chars")
    origin = clean_origin(body.get("origin"))
    if origin is False:
        return err(400, "origin must be 1-64 chars of [A-Za-z0-9._-]")
    policy = chain_policy(origin, body.get("chain"))
    if policy is False:
        return err(400, "chain policy request malformed or looser than service config")
    try:
        event_id = store_event(text, origin=origin, policy=policy)
    except Exception as exc:
        return err(503, str(exc))
    return ok({"id": event_id})


@app.post("/api/bidipoqo/submit-machine")
async def submit_machine(request: Request):
    # machine submit (tasks api dispatch): same signing/storage code
    # path as /submit, type hardcoded freeform, but auth is the bearer
    # submit token only — no session cookie — and the text cap is 20000.
    """POST /api/bidipoqo/submit-machine -- bearer-token freeform submit.

    same signing/storage as /submit (store_event), different door:
    machine auth instead of a session, 20000-char cap instead of 2000,
    for programmatic dispatchers (e.g. tasks api, the bouncer daemon's
    /ai command). body {text, origin?}: origin is the optional declared
    submitter label carried in the signed manifest -- machine
    submitters are exactly who attribution matters for. 401s outright
    when BIDIPOQO_SUBMIT_TOKEN is unset.
    """
    if not authed_machine(request):
        return err(401, "unauthorized")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    text = clean_text(body.get("text"), max_chars=MAX_MACHINE_TEXT)
    if text is None:
        return err(400, "text is required, max 20000 chars")
    origin = clean_origin(body.get("origin"))
    if origin is False:
        return err(400, "origin must be 1-64 chars of [A-Za-z0-9._-]")
    policy = chain_policy(origin, body.get("chain"))
    if policy is False:
        return err(400, "chain policy request malformed or looser than service config")
    try:
        event_id = store_event(text, origin=origin, policy=policy)
    except Exception as exc:
        return err(503, str(exc))
    return ok({"id": event_id})


def store_event(text, origin=None, policy=None):
    """sign a freeform event and queue it. shared by /submit and
    /submit-machine; returns the new event id, raises on sign failure.

    every job is turn 1 of a chain named by its own id: origin (when
    declared) and manifest.chain {id, turn 1, parent_id null,
    turn_cap, started_at, deadline_at} go into the manifest before
    signing, so the signature covers linkage and policy and both
    travel with the job into the spool, the worker's result, and its
    report. policy is resolved by chain_policy (service config,
    per-origin override, optional tighter request). the chain row is
    recorded here so /status reads working from the moment of submit.
    """
    if policy is None:
        policy = chain_policy(origin)
    now = datetime.now(timezone.utc)
    event_id = new_event_id(now)
    timestamp = iso_utc(now)
    expires_at = iso_utc(
        datetime.fromtimestamp(now.timestamp() + EVENT_TTL_SECONDS, tz=timezone.utc)
    )
    deadline_at = iso_utc(datetime.fromtimestamp(
        now.timestamp() + policy["deadline_seconds"], tz=timezone.utc))
    payload_url = "%s/api/bidipoqo/payload?id=%s" % (public_base(), event_id)
    chain = {"id": event_id, "turn": 1, "parent_id": None,
             "turn_cap": policy["turn_cap"], "started_at": timestamp,
             "deadline_at": deadline_at}
    manifest = {
        "inputs": [payload_url],
        "outputs": ["~/hooks/spool/%s/out/%s.json"
                    % (handler_for_origin(origin), event_id)],
        "chain": chain,
    }
    if origin is not None:
        manifest["origin"] = origin
    fields = {
        "id": event_id,
        "type": "freeform",
        "timestamp": timestamp,
        "expires_at": expires_at,
        "manifest": manifest,
        "payload_url": payload_url,
    }
    signature = sign_event(fields)
    event = dict(fields)
    event["signature"] = signature
    payload = {"message": text}

    conn = db()
    kv_set(conn, "payloads", event_id, json.dumps(payload))
    kv_set(conn, "events", event_id, json.dumps(event))
    conn.execute("INSERT OR IGNORE INTO pending (id) VALUES (?)", (event_id,))
    conn.commit()
    record_chain(conn, chain, origin=origin)
    conn.close()
    # push transport phase 1: wake bridge sse subscribers. after the
    # commit, so their /pending refetch always sees this event.
    notify_pending(event_id)
    return event_id


@app.get("/api/bidipoqo/payload")
async def payload(request: Request):
    """GET /api/bidipoqo/payload?id=bp-... -- the stored payload json, public.

    public on purpose: the worker's harness downloads this url with no
    credentials, and the payload is inert without a signed event
    pointing at it -- only the key holder can sign one. the id format
    is validated and unknown/expired ids 404.
    """
    event_id = request.query_params.get("id", "")
    if not valid_id(event_id):
        return err(400, "invalid id")
    conn = db()
    raw = kv_get(conn, "payloads", event_id)
    conn.close()
    if not raw:
        return err(404, "not found")
    try:
        data = json.loads(raw)
    except Exception:
        return err(502, "stored payload is not json")
    return JSONResponse(status_code=200, content=data)


@app.get("/api/bidipoqo/status")
async def status(request: Request):
    """GET /api/bidipoqo/status?id=bp-... -- chain status, ui or machine authed.

    ui session (cookie or session bearer) or machine bearer
    (BIDIPOQO_SUBMIT_TOKEN): the machine form lets a programmatic
    dispatcher that submitted via /submit-machine poll for the result
    it will deliver itself (the bouncer daemon's /ai command does
    exactly this -- the worker only answers, the daemon posts).

    the id is the original job id (the chain handle across
    continuations) or any turn's job id. response carries both the
    legacy status (pending | ok | needs | error, so existing clients
    keep working) and the chain contract: chain_state working |
    waiting-on-needs | done | failed, a chain object {id, origin,
    turn, turn_cap, deadline_at, state}, answer when done, needs +
    proof while waiting, error naming the stall when failed, and
    result (the final turn's result when done, the latest turn's
    otherwise). intermediate needs never reads as done or failed;
    cap/deadline expiry reads as failed, never a silent hang.
    consumers act only on chain_state done/failed.
    """
    if not (authed_ui(request) or authed_machine(request)):
        return err(401, "unauthorized")
    event_id = request.query_params.get("id", "")
    if not valid_id(event_id):
        return err(400, "invalid id")
    conn = db()
    view = chain_view(conn, event_id)
    raw = kv_get(conn, "results", event_id) if view is None else None
    conn.close()
    if view is None:
        # legacy path: a result with no chain rows (pre-chaining job,
        # or a connector result the bridge posted without metadata)
        if not raw:
            return ok({"id": event_id, "status": "pending", "result": None,
                       "chain_state": "working", "chain": None,
                       "answer": None})
        try:
            result = json.loads(raw)
        except Exception:
            result = {"raw": raw}
        details = _turn_details(result)
        if isinstance(result, dict) and result.get("status") == "error":
            legacy, state = "error", "failed"
        elif details.get("done") is False:
            legacy, state = "needs", "waiting-on-needs"
        else:
            legacy, state = "ok", "done"
        return ok({"id": event_id, "status": legacy, "result": result,
                   "chain_state": state, "chain": None,
                   "answer": details.get("answer") if state == "done" else None})
    legacy = {"working": "pending", "waiting-on-needs": "needs",
              "done": "ok", "failed": "error"}[view["state"]]
    # while a continuation turn is working, the latest result on file
    # is the previous needs turn: legacy clients must keep polling,
    # so that reads as needs, not pending-with-a-result.
    if view["state"] == "working" and view["result"] is not None:
        legacy = "needs"
    return ok({"id": event_id, "status": legacy, "result": view["result"],
               "chain_state": view["state"], "chain": view["chain"],
               "answer": view["answer"], "needs": view["needs"],
               "proof": view["proof"], "error": view["error"]})


@app.get("/api/bidipoqo/bridge/events")
@app.get("/bridge/events")
async def bridge_events(request: Request):
    """GET /api/bidipoqo/bridge/events -- bridge-authed sse push stream.

    push transport phase 1: emits `event: pending` with {"id": ...}
    whenever store_event queues a signed event (both submit paths),
    preceded on connect by a backlog frame per currently-pending id
    and punctuated by `: heartbeat` comments every
    BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS (default 15). the bridge daemon
    reacts by fetching /pending and claiming exactly as sync does;
    the stream carries ids only, never event bodies, so the signed
    event still moves through the one audited pending/claim path.
    /bridge/events is an alias for the same handler. no bridge token
    configured means nobody is authed (fail closed, like pending).
    """
    if not authed_bridge(request):
        return err(401, "unauthorized")
    return StreamingResponse(
        _bridge_event_stream(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/api/bidipoqo/pending")
async def pending(request: Request):
    """GET /api/bidipoqo/pending -- bridge-authed unclaimed signed events.

    the pull half of the bridge sync: events still in pending and not
    yet claimed. the bridge writes each to the vm spool, then claims
    it; until then it is re-offered on every poll, which is what makes
    a lost claim self-healing.
    """
    if not authed_bridge(request):
        return err(401, "unauthorized")
    conn = db()
    prune(conn)
    ids = [row[0] for row in conn.execute("SELECT id FROM pending").fetchall()]
    claimed = {row[0] for row in conn.execute("SELECT id FROM claimed").fetchall()}
    events = []
    for event_id in ids:
        if event_id in claimed:
            continue
        raw = kv_get(conn, "events", event_id)
        if not raw:
            continue
        try:
            events.append(json.loads(raw))
        except Exception:
            continue
    conn.close()
    return ok({"events": events})


@app.post("/api/bidipoqo/claim")
async def claim(request: Request):
    """POST /api/bidipoqo/claim {id} -- bridge-authed claim of one event.

    moves the id pending -> claimed so it stops being offered. claiming
    an unknown id is accepted (idempotent): the bridge may re-claim
    after a crash, and that must not error the sync.
    """
    if not authed_bridge(request):
        return err(401, "unauthorized")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    if not valid_id(body.get("id")):
        return err(400, "invalid id")
    conn = db()
    conn.execute("INSERT OR IGNORE INTO claimed (id) VALUES (?)", (body["id"],))
    conn.execute("DELETE FROM pending WHERE id = ?", (body["id"],))
    conn.commit()
    conn.close()
    return ok({"id": body["id"]})


@app.post("/api/bidipoqo/result")
async def result(request: Request):
    """POST /api/bidipoqo/result {id, result, chain?, origin?} -- bridge push.

    stores the worker result by id for /status to serve, and records
    the chain turn for aggregation. stored without requiring a prior
    event on this service: connector-submitted jobs (signed on the vm,
    same bp- id format) report back through here too. re-posts are
    accepted and replace the stored turn: the bridge re-posts when a
    result file's hash changes (a chain turn's result can be updated),
    so exactly-once-per-id would silently drop chain progress. chain
    metadata comes from the body when the bridge read it off the
    signed processing event (mechanical, not worker-dependent), else
    from result.details.chain. chain results are retained until
    deadline+grace, past the 1h event ttl.
    """
    if not authed_bridge(request):
        return err(401, "unauthorized")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    if not valid_id(body.get("id")):
        return err(400, "invalid id")
    if not isinstance(body.get("result"), dict):
        return err(400, "result is required")
    chain = body.get("chain")
    if chain is not None and not valid_chain(chain):
        return err(400, "invalid chain")
    origin = clean_origin(body.get("origin"))
    if origin is False:
        return err(400, "invalid origin")
    result_obj = body["result"]
    if chain is None and valid_chain(_turn_details(result_obj).get("chain")):
        chain = _turn_details(result_obj)["chain"]
    if origin is None:
        declared = _turn_details(result_obj).get("origin")
        origin = declared if clean_origin(declared) else None
    conn = db()
    if chain is not None:
        deadline = parse_iso_epoch(chain.get("deadline_at") or "")
        ttl = max(EVENT_TTL_SECONDS,
                  _chain_expiry(deadline) - int(time.time()))
        kv_set(conn, "results", body["id"], json.dumps(result_obj), ttl=ttl)
        record_chain_turn(conn, body["id"], chain, origin=origin,
                          result=result_obj)
    else:
        kv_set(conn, "results", body["id"], json.dumps(result_obj))
    conn.close()
    return ok({"id": body["id"]})


@app.post("/api/bidipoqo/chain-turn")
async def chain_turn(request: Request):
    """POST /api/bidipoqo/chain-turn {id, chain, origin?} -- bridge report.

    a continuation turn was claimed on the vm and is working. without
    this, /status would keep reading waiting-on-needs (the previous
    turn's result) while the continuation runs; with it, chain_state
    reads working until the turn's result posts. idempotent: the
    bridge reports each turn once, a repeat changes nothing.
    """
    if not authed_bridge(request):
        return err(401, "unauthorized")
    try:
        body = await read_json(request)
    except Exception:
        return err(400, "invalid json")
    if not valid_id(body.get("id")):
        return err(400, "invalid id")
    if not valid_chain(body.get("chain")):
        return err(400, "invalid chain")
    origin = clean_origin(body.get("origin"))
    if origin is False:
        return err(400, "invalid origin")
    conn = db()
    record_chain_turn(conn, body["id"], body["chain"], origin=origin,
                      result=None)
    conn.close()
    return ok({"id": body["id"]})


def check_config():
    """fail closed: every required secret must be present before serving."""
    missing = []
    if not env("BIDIPOQO_UI_PASSCODE_HASH") and not env("BIDIPOQO_UI_PASSCODE"):
        missing.append("BIDIPOQO_UI_PASSCODE_HASH (or BIDIPOQO_UI_PASSCODE)")
    if not env("BIDIPOQO_BRIDGE_TOKEN"):
        missing.append("BIDIPOQO_BRIDGE_TOKEN")
    key_path = publisher_key_path()
    if not os.path.isfile(key_path):
        missing.append("publisher private key file: %s" % key_path)
    else:
        probe = subprocess.run(
            ["openssl", "pkey", "-in", key_path, "-noout", "-check"],
            capture_output=True,
            timeout=10,
        )
        if probe.returncode != 0:
            missing.append("publisher private key unreadable: %s" % key_path)
    if missing:
        for item in missing:
            print("bidipoqo: missing config: %s" % item, file=sys.stderr)
        sys.exit(1)


@app.on_event("startup")
async def startup():
    """startup hook: fail closed on missing config, prune expired rows.

    check_config exits non-zero before serving if the passcode, bridge
    token, or publisher key is missing/unreadable -- a half-configured
    publisher that signs nothing (or auths nobody) is worse than a
    service that visibly refuses to start.
    """
    check_config()
    conn = db()
    prune(conn)
    conn.close()
