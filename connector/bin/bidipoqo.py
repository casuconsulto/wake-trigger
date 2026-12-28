#!/usr/bin/env python3
"""bidipoqo connector helper — direct local publisher.

this is the main-agent-only submit path. it does NOT use the web api
or the passcode: the passcode gates the web interface, not the main
agent. instead it publishes the way the repo's own tooling does:

  1. write the payload {"message": text} to ~/hooks/payloads/<id>.json
  2. make sure the local payload server is running on 127.0.0.1:8765
     (it serves the payload dir over loopback; the worker resolves
     local.casuconsulto.click to it with WAKE_CURL_RESOLVE)
  3. sign the event with the repo harness sign cli, by path only —
     this helper never reads the private key itself — and write the
     signed event straight into ~/hooks/spool/<handler>/in/
  4. the hook picks it up within ~5s, the worker verifies and runs it,
     and the result lands in ~/hooks/spool/<handler>/out/<id>.json

the payload url is http://local.casuconsulto.click:8765/payload/<id>.json.
the host ends with the trusted domain, so the harness host check
passes, and the worker resolves it to loopback per the prompt. ids
are bp-format, the same as the api's, so the bridge posts connector
results back to the api exactly like web results (the /result
endpoint stores by id without requiring a prior event).

commands:
  submit --text "..." [--type freeform|deploy-wordspace]
         [--export-path <path>] [--ttl-seconds 3600] [--input <url> ...]
         [--origin <label>] [--turn-cap N] [--deadline-seconds N]
                                                sign + spool a job
                                                (default type freeform;
                                                deploy-wordspace payload
                                                is {"export_path": ...}
                                                or {}; origin is the
                                                declared submitter label
                                                signed into the manifest,
                                                default "connector"; every
                                                job is turn 1 of a chain
                                                named by its id, policy
                                                flags only tighten)
  submit --chain <original-id> --text "..."   continuation turn: the
  continue --chain <original-id> --text "..." main agent executed the
                                                needs block; text is what
                                                was done + proof to verify.
                                                linkage, turn counting,
                                                origin/cap/deadline
                                                inheritance, and context
                                                files are mechanical
  chain-status --chain <original-id>          authoritative local chain
                                                state from the spool
  wait --chain <original-id> [--timeout 300]  poll chain until done/failed
  publish-context --name <name>.json --file <path>
                                                publish a context file for
                                                follow-up manifests
  result --id bp-...                          read a job's result (or state)
  wait --id bp-... [--timeout 300]            poll spool/out until done
  list [--limit 10]                           recent results, newest first
  health                                      public api health read
  payload --id bp-...                         public api payload read

submit text is capped at 100000 chars (the api caps web submits at
2000; the local path has no such cap, which is what lets the loop
probe payloads over the cap). the harness itself enforces no size cap.

usage: python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py <command> [options]
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

BASE_URL = "https://api.casuconsulto.click/bidipoqo"
HARNESS = os.path.expanduser("~/workspace/wake-trigger/harness/harness.py")
SERVER = os.path.expanduser("~/workspace/custom-connectors/custom.bidipoqo/bin/payload_server.py")
PAYLOAD_DIR = os.path.expanduser("~/hooks/payloads")
# per-handler spool dirs (phase 2 partition b): submit routes by
# origin via the registry; lookups search every handler dir.
sys.path.insert(0, os.path.expanduser("~/workspace/wake-trigger/hooks"))
import spool_layout  # noqa: E402

SPOOL_ROOT = spool_layout.spool_root()


def _kind_dirs(kind):
    if SPOOL_ROOT != spool_layout.spool_root():
        os.environ["WAKE_SPOOL_ROOT"] = SPOOL_ROOT
    return spool_layout.kind_dirs(kind, include_legacy=True)


def _handler_dirs(origin):
    if SPOOL_ROOT != spool_layout.spool_root():
        os.environ["WAKE_SPOOL_ROOT"] = SPOOL_ROOT
    handler = spool_layout.handler_for_origin(origin)
    return (spool_layout.kind_dir(handler, "in"),
            spool_layout.kind_dir(handler, "out"))
CONFIG_PATH = os.path.expanduser("~/.config/wake-trigger/config.json")
STATE_DIR = os.path.expanduser("~/hooks/state/wake-trigger")
SERVER_PORT = 8765
SERVER_HOST = "local.casuconsulto.click"
MAX_TEXT_CHARS = 100000
ID_RE = re.compile(r"^bp-\d{8}-\d{6}-[0-9a-f]{6}$")


def eprint(*args):
    print(*args, file=sys.stderr)


def new_event_id(now=None):
    """bp-YYYYMMDD-HHMMSS-<6 hex> id, same format the api mints.

    shared format is deliberate: the bridge posts connector results back
    to the api by id, and the api validates ids against this shape.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    return "bp-%s-%s" % (stamp, uuid.uuid4().hex[:6])


def payload_url(job_id):
    """trusted-domain url the worker downloads this job's payload from.

    local.casuconsulto.click passes the harness host check; the worker
    resolves it to the loopback payload server via WAKE_CURL_RESOLVE
    (hooks/PROMPT.md), so the payload never leaves the vm.
    """
    return "http://%s:%d/payload/%s.json" % (SERVER_HOST, SERVER_PORT, job_id)


def server_health():
    """true iff the loopback payload server answers /health."""
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/health" % SERVER_PORT, timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


def ensure_server():
    """start the loopback payload server if it is not already up.

    detached (own session) so it outlives this cli invocation, with
    pid/log under the wake-trigger state dir. submit depends on it: the
    signed event points at its url, so a dead server means the worker's
    payload download fails and the job is rejected.
    """
    if server_health():
        return True
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(PAYLOAD_DIR, exist_ok=True)
    log_path = os.path.join(STATE_DIR, "payload-server.log")
    pid_path = os.path.join(STATE_DIR, "payload-server.pid")
    log_f = open(log_path, "ab")
    proc = subprocess.Popen(
        [sys.executable, SERVER, "--port", str(SERVER_PORT), "--dir", PAYLOAD_DIR],
        stdin=subprocess.DEVNULL, stdout=log_f, stderr=log_f,
        start_new_session=True, close_fds=True)
    with open(pid_path, "w", encoding="utf-8") as f:
        f.write(str(proc.pid) + "\n")
    for _ in range(25):
        if server_health():
            return True
        time.sleep(0.2)
    eprint("error: payload server did not come up; see %s" % log_path)
    return False


def atomic_write_json(path, obj):
    """write json via temp file in the same dir, then rename into place.

    payload and context files are read by the worker over http while
    this cli may be writing the next one; readers must see whole files.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.rename(tmp, path)


def prune_payloads(max_age_seconds=86400):
    """delete payload files older than a day (best effort).

    payloads are single-job and the event ttl is an hour; anything a day
    old is unreachable. failures are ignored -- pruning must never block
    a submit.
    """
    now = time.time()
    try:
        for name in os.listdir(PAYLOAD_DIR):
            if not name.endswith(".json"):
                continue
            path = os.path.join(PAYLOAD_DIR, name)
            try:
                if now - os.path.getmtime(path) > max_age_seconds:
                    os.unlink(path)
            except OSError:
                pass
    except OSError:
        pass


CONTEXT_DIR = os.path.join(PAYLOAD_DIR, "context")
CONTEXT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]+\.json$")


def context_url(name):
    """trusted-domain url for a published context file (manifest input)."""
    return "http://%s:%d/context/%s" % (SERVER_HOST, SERVER_PORT, name)


def cmd_publish_context(name, file_path):
    """publish-context: stage a json file for follow-up manifests.

    multi-turn context passes by file, not by side chat: a follow-up
    event lists this url in its manifest inputs, and the worker reads
    the previous turn's state through the manifest -- the sanctioned
    read path. name is restricted to a safe .json filename because it
    becomes a path under the payload dir. prints {name, url}.
    """
    if not name or not CONTEXT_NAME_RE.match(name):
        eprint("error: --name must be a safe .json filename, e.g. w1-context.json")
        return 2
    if not file_path or not os.path.isfile(file_path):
        eprint("error: --file must be an existing file")
        return 2
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception as exc:
        eprint("error: context file is not valid json: %s" % exc)
        return 2
    if not ensure_server():
        return 1
    atomic_write_json(os.path.join(CONTEXT_DIR, name), obj)
    print(json.dumps({"name": name, "url": context_url(name)}, sort_keys=True))
    return 0


JOB_TYPES = {"freeform", "deploy-wordspace"}
# manifest.origin rule, mirrored in harness.valid_origin.
ORIGIN_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_ORIGIN = "connector"


# ------------------------------------------------------------------ chains
# chaining is a bidipoqo service feature (dec 11, 2026): every job is
# turn 1 of a chain named by its id; a worker turn returns done+answer
# or needs+proof; the main agent executes the needs block and submits
# a continuation here. linkage lives in the signed manifest.chain;
# this helper reads chain state back from the spool (signed events in
# processing/in/rejected + results in out) so turn counting, origin
# inheritance, and single-flight are mechanical, not hand-assembled.

DEFAULT_TURN_CAP = 10
DEFAULT_DEADLINE_SECONDS = 3600


def _policy_int(value, default, maximum):
    """config int with fallback; malformed config never widens policy."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return min(number, maximum) if number >= 1 else default


def chain_policy(origin, turn_cap=None, deadline_seconds=None):
    """resolve {turn_cap, deadline_seconds} for a connector-born chain.

    env WAKE_CHAIN_TURN_CAP / WAKE_CHAIN_DEADLINE_SECONDS, narrowed by
    ~/.config/wake-trigger/config.json chain_policy
    {"default": {...}, "origins": {"hardchats": {...}}}, then by the
    submit flags -- flags only tighten, mirroring the service rule.
    returns the policy dict, or None when a flag tries to loosen.
    """
    cap = _policy_int(os.environ.get("WAKE_CHAIN_TURN_CAP"),
                      DEFAULT_TURN_CAP, 1000)
    deadline = _policy_int(os.environ.get("WAKE_CHAIN_DEADLINE_SECONDS"),
                           DEFAULT_DEADLINE_SECONDS, 86400)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        policy_cfg = cfg.get("chain_policy") or {}
    except Exception:
        policy_cfg = {}
    for section in (policy_cfg.get("default"),
                    (policy_cfg.get("origins") or {}).get(origin)):
        if isinstance(section, dict):
            if "turn_cap" in section:
                cap = min(cap, _policy_int(section["turn_cap"], cap, 1000))
            if "deadline_seconds" in section:
                deadline = min(deadline, _policy_int(
                    section["deadline_seconds"], deadline, 86400))
    for value, ceiling in ((turn_cap, cap), (deadline_seconds, deadline)):
        if value is not None and (not isinstance(value, int)
                                  or value < 1 or value > ceiling):
            return None
    return {"turn_cap": turn_cap or cap,
            "deadline_seconds": deadline_seconds or deadline}


def _read_json(path):
    """parsed json file or None; spool scans never raise."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(stamp):
    try:
        text = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        return datetime.fromisoformat(text)
    except Exception:
        return None


def scan_chain(chain_id):
    """local chain state from the spool, or None when unknown.

    turns are keyed by job id from signed events (processing/in/
    rejected, manifest.chain) and results (out, details.chain). a
    legacy job with no chain metadata reads as turn 1 of a chain
    named by its own id, so pre-chaining needs jobs can be continued.
    returns {id, origin, turn_cap, started_at, deadline_at, turns:
    [{id, turn, parent_id, event, result}]} sorted by turn.
    """
    turns = {}

    def entry(job_id):
        return turns.setdefault(job_id, {"id": job_id, "turn": None,
                                         "parent_id": None,
                                         "event": None, "result": None,
                                         "chain": None, "origin": None})

    for spool in (_kind_dirs("processing") + _kind_dirs("in")
                  + _kind_dirs("rejected")):
        try:
            names = os.listdir(spool)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".json") or ".tmp." in name:
                continue
            event = _read_json(os.path.join(spool, name))
            if not isinstance(event, dict):
                continue
            manifest = event.get("manifest") or {}
            chain = manifest.get("chain")
            job_id = event.get("id") or name[:-5]
            if isinstance(chain, dict) and chain.get("id") == chain_id:
                e = entry(job_id)
                e["event"] = event
                e["chain"] = chain
                e["turn"] = chain.get("turn")
                e["parent_id"] = chain.get("parent_id")
                e["origin"] = manifest.get("origin") or e["origin"]
            elif job_id == chain_id and chain is None:
                e = entry(job_id)
                e["event"] = event
                e["turn"] = e["turn"] or 1
                e["origin"] = manifest.get("origin") or e["origin"]
    out_files = []
    for spool_out in _kind_dirs("out"):
        try:
            out_files += [(spool_out, n) for n in os.listdir(spool_out)]
        except OSError:
            continue
    for spool_out, name in out_files:
        if not name.endswith(".json") or ".tmp." in name:
            continue
        result = _read_json(os.path.join(spool_out, name))
        if not isinstance(result, dict):
            continue
        details = result.get("details") or {}
        chain = details.get("chain")
        job_id = result.get("id") or name[:-5]
        if isinstance(chain, dict) and chain.get("id") == chain_id:
            e = entry(job_id)
            e["result"] = result
            e["chain"] = e["chain"] or chain
            e["turn"] = e["turn"] or chain.get("turn")
            e["parent_id"] = e["parent_id"] or chain.get("parent_id")
            e["origin"] = details.get("origin") or e["origin"]
        elif job_id == chain_id and chain is None:
            e = entry(job_id)
            e["result"] = result
            e["turn"] = e["turn"] or 1
            e["origin"] = details.get("origin") or e["origin"]
    if not turns:
        return None
    ordered = sorted(turns.values(),
                       key=lambda e: (e["turn"] or 999, e["id"]))
    meta = next((e["chain"] for e in ordered if e["chain"]), None) or {}
    origin = next((e["origin"] for e in ordered if e["origin"]), None)
    return {"id": chain_id, "origin": origin or "unknown",
            "turn_cap": meta.get("turn_cap"),
            "started_at": meta.get("started_at"),
            "deadline_at": meta.get("deadline_at"),
            "turns": ordered}


def aggregate_local_chain(chain, now=None):
    """chain_state from scan_chain output; mirrors service aggregation.

    earliest done wins; needs at cap / past deadline is failed naming
    the stall; a claimed turn with no result is working.
    """
    now = now or datetime.now(timezone.utc)
    deadline = _parse_iso(chain["deadline_at"]) if chain["deadline_at"] else None
    cap = chain["turn_cap"]
    turns = chain["turns"]
    out = {"id": chain["id"], "origin": chain["origin"],
           "turn": turns[-1]["turn"] if turns else 1,
           "turn_cap": cap, "deadline_at": chain["deadline_at"],
           "chain_state": "working", "answer": None, "needs": None,
           "proof": None, "error": None,
           "turns": [{"id": e["id"], "turn": e["turn"],
                      "parent_id": e["parent_id"],
                      "has_result": e["result"] is not None}
                     for e in turns]}
    for e in turns:
        result = e["result"]
        if not isinstance(result, dict) or result.get("status") != "ok":
            continue
        details = result.get("details") or {}
        if details.get("done") is True or "done" not in details:
            out.update(chain_state="done", turn=e["turn"],
                       answer=details.get("answer", result.get("summary")))
            return out
    latest = turns[-1] if turns else None
    if latest is None or latest["result"] is None:
        if deadline and now > deadline:
            out.update(chain_state="failed",
                       error="chain deadline exceeded while turn %d was working"
                             % out["turn"])
        return out
    result = latest["result"]
    details = result.get("details") or {}
    if result.get("status") == "error":
        out.update(chain_state="failed",
                   error=result.get("summary") or "turn failed")
    elif details.get("done") is False:
        out.update(needs=details.get("needs"), proof=details.get("proof"))
        if cap and latest["turn"] and latest["turn"] >= cap:
            out.update(chain_state="failed",
                       error="chain turn cap %d reached at turn %d; "
                             "stalled on needs" % (cap, latest["turn"]))
        elif deadline and now > deadline:
            out.update(chain_state="failed",
                       error="chain deadline exceeded at turn %d; "
                             "stalled on needs" % latest["turn"])
        else:
            out["chain_state"] = "waiting-on-needs"
    return out


def cmd_submit(text, ttl_seconds, extra_inputs, text_file=None,
               job_type="freeform", export_path=None, origin=DEFAULT_ORIGIN,
               turn_cap=None, deadline_seconds=None, chain=None):
    """submit: sign and spool one job as a direct local publisher.

    writes the payload ({"message": text} for freeform, {"export_path"}
    or {} for deploy-wordspace), ensures the payload server, then signs
    via the harness cli by path -- this helper never reads the private
    key itself. the event lands straight in spool/in for the hook; no
    web api, no passcode (that gates the web ui, not the main agent).
    extra_inputs are appended to the manifest inputs (e.g. context urls
    from publish-context). origin is the declared submitter label
    signed into the manifest (default "connector"; pass --origin to
    attribute the job to a specific caller). self-reported, for
    tracking, not auth. every job is turn 1 of a chain named by its
    id unless chain metadata is passed (continuation, see
    cmd_continue): manifest.chain carries linkage + policy, signed.
    prints {id, type, origin, chain, payload_url}.
    """
    if job_type not in JOB_TYPES:
        eprint("error: --type must be one of %s" % sorted(JOB_TYPES))
        return 2
    if not isinstance(origin, str) or not ORIGIN_RE.match(origin):
        eprint("error: --origin must be 1-64 chars of [A-Za-z0-9._-]")
        return 2
    if job_type == "deploy-wordspace":
        payload = {"export_path": export_path} if export_path else {}
        text = None
    else:
        payload = None
        if text_file:
            try:
                with open(os.path.expanduser(text_file), "r", encoding="utf-8") as f:
                    text = f.read()
            except Exception as exc:
                eprint("error: cannot read --text-file: %s" % exc)
                return 2
        if not text or not text.strip():
            eprint("error: --text is required and must not be empty")
            return 2
        if len(text) > MAX_TEXT_CHARS:
            eprint("error: text is %d chars, max is %d" % (len(text), MAX_TEXT_CHARS))
            return 2
    policy = None
    if chain is None:
        policy = chain_policy(origin, turn_cap, deadline_seconds)
        if policy is None:
            eprint("error: --turn-cap/--deadline-seconds may only tighten chain policy")
            return 2
    if not ensure_server():
        return 1
    prune_payloads()
    job_id = new_event_id()
    if chain is None:
        started = datetime.now(timezone.utc)
        chain = {"id": job_id, "turn": 1, "parent_id": None,
                 "turn_cap": policy["turn_cap"],
                 "started_at": _iso(started),
                 "deadline_at": _iso(started + timedelta(
                     seconds=policy["deadline_seconds"]))}
    url = payload_url(job_id)
    if payload is None:
        payload = {"message": text}
    atomic_write_json(os.path.join(PAYLOAD_DIR, job_id + ".json"), payload)
    spool_in, spool_out = _handler_dirs(origin)
    manifest = {"inputs": [url] + list(extra_inputs),
                "outputs": [os.path.join(spool_out, job_id + ".json")],
                "origin": origin, "chain": chain}
    cmd = [sys.executable, HARNESS, "sign",
           "--type", job_type,
           "--id", job_id,
           "--manifest", json.dumps(manifest),
           "--payload-url", url,
           "--ttl-seconds", str(ttl_seconds),
           "--out-dir", spool_in]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        eprint("error: harness sign failed: %s" % result.stderr.strip())
        return 1
    print(json.dumps({"id": job_id, "type": job_type, "origin": origin,
                      "chain": chain, "payload_url": url}, sort_keys=True))
    return 0


def cmd_chain_status(chain_id):
    """chain-status: authoritative local chain state from the spool.

    the main agent reads this before acting on a needs wake/handoff:
    handoff text can duplicate, spool state cannot. prints the
    aggregate {id, origin, turn, turn_cap, deadline_at, chain_state,
    answer, needs, proof, error, turns}.
    """
    if not chain_id or not ID_RE.match(chain_id):
        eprint("error: --chain must be a bp-YYYYMMDD-HHMMSS-xxxxxx id")
        return 2
    chain = scan_chain(chain_id)
    if chain is None:
        print(json.dumps({"id": chain_id, "chain_state": "unknown"},
                         sort_keys=True))
        return 1
    print(json.dumps(aggregate_local_chain(chain), sort_keys=True))
    return 0


def cmd_continue(chain_id, text, ttl_seconds=3600):
    """continue: submit the next turn of a chain waiting on needs.

    the main agent executed the needs block; text is what was done
    plus the proof to verify. everything else is mechanical: linkage
    and turn number from spool state, origin/cap/deadline inherited
    from the chain (never re-declared), previous-context and
    new-information files published and declared as manifest inputs
    (context by file, dec 9). refusals, all before signing: unknown
    chain, chain not waiting-on-needs, a next turn already exists
    (single-flight -- parallel retries cannot branch the chain),
    cap/deadline already exceeded, or the needs result does not match
    a signed processing event (an unsigned result file alone cannot
    mint a signed continuation under the chain's origin).
    """
    if not chain_id or not ID_RE.match(chain_id):
        eprint("error: --chain must be a bp-YYYYMMDD-HHMMSS-xxxxxx id")
        return 2
    if not text or not text.strip():
        eprint("error: --text is required: what was done + proof to verify")
        return 2
    if len(text) > MAX_TEXT_CHARS:
        eprint("error: text is %d chars, max is %d" % (len(text), MAX_TEXT_CHARS))
        return 2
    chain = scan_chain(chain_id)
    if chain is None:
        eprint("error: unknown chain %s (no spool state)" % chain_id)
        return 1
    agg = aggregate_local_chain(chain)
    if agg["chain_state"] != "waiting-on-needs":
        eprint("error: chain %s is %s, not waiting-on-needs%s"
               % (chain_id, agg["chain_state"],
                  (" (%s)" % agg["error"]) if agg["error"] else ""))
        return 1
    latest = chain["turns"][-1]
    next_turn = (latest["turn"] or 1) + 1
    if any(e["turn"] and e["turn"] >= next_turn for e in chain["turns"]):
        eprint("error: turn %d of chain %s already exists (single-flight)"
               % (next_turn, chain_id))
        return 1
    # the needs result must match a signed event: manifest.chain on
    # the processing event names this chain and turn (legacy turn 1
    # has no chain in the manifest; its event id is the chain id).
    event = latest["event"]
    if not isinstance(event, dict):
        eprint("error: no signed event on file for turn %d of chain %s; "
               "refusing to continue from an unsigned result alone"
               % (latest["turn"], chain_id))
        return 1
    manifest_chain = (event.get("manifest") or {}).get("chain")
    result_chain = ((latest["result"].get("details") or {}).get("chain")
                    if isinstance(latest["result"], dict) else None)
    # event and result must agree on which turn this is: scan_chain
    # merges them into one entry, so compare the two sources directly
    # or a doctored result turn rides the signed event's turn.
    if manifest_chain is not None and (
            manifest_chain.get("id") != chain_id
            or manifest_chain.get("turn") != latest["turn"]
            or (isinstance(result_chain, dict) and (
                result_chain.get("id") != chain_id
                or result_chain.get("turn") != manifest_chain.get("turn")))):
        eprint("error: signed event chain metadata does not match needs result")
        return 1
    origin = chain["origin"] if chain["origin"] != "unknown" else DEFAULT_ORIGIN
    cap = chain["turn_cap"]
    if cap is None:
        cap = chain_policy(origin)["turn_cap"]
    started_at = chain["started_at"] or _iso(datetime.now(timezone.utc))
    deadline_at = chain["deadline_at"]
    if deadline_at is None:
        started = _parse_iso(started_at) or datetime.now(timezone.utc)
        deadline_at = _iso(started + timedelta(
            seconds=chain_policy(origin)["deadline_seconds"]))
    previous = {
        "chain_id": chain_id, "origin": origin,
        "request": ((latest["result"].get("details") or {}).get("request")),
        "turns": [{"id": e["id"], "turn": e["turn"],
                   "summary": (e["result"] or {}).get("summary"),
                   "details": (e["result"] or {}).get("details")}
                  for e in chain["turns"]],
    }
    new_info = {"chain_id": chain_id, "turn": next_turn,
                "main_agent_report": text,
                "needs": agg["needs"], "proof": agg["proof"]}
    if not ensure_server():
        return 1
    prev_name = "%s-turn%d-previous.json" % (chain_id, next_turn)
    info_name = "%s-turn%d-new-info.json" % (chain_id, next_turn)
    atomic_write_json(os.path.join(CONTEXT_DIR, prev_name), previous)
    atomic_write_json(os.path.join(CONTEXT_DIR, info_name), new_info)
    message = (
        "chain continuation: turn %d of chain %s (origin: %s). "
        "the previous turn returned needs; the main agent executed it "
        "and reports in the new-information context file. read both "
        "manifest context inputs (previous-context, then "
        "new-information), verify the proof with your own tools -- do "
        "not take the report on trust -- then finish the original "
        "request. return details.done true with details.answer (the "
        "final answer for the consumer, not just 'verified'), or "
        "details.done false with a fresh needs block + proof if more "
        "main-agent work is required. carry details.request, "
        "details.origin, and details.chain forward."
        % (next_turn, chain_id, origin))
    chain_meta = {"id": chain_id, "turn": next_turn,
                  "parent_id": latest["id"], "turn_cap": cap,
                  "started_at": started_at, "deadline_at": deadline_at}
    return cmd_submit(message, ttl_seconds,
                      [context_url(prev_name), context_url(info_name)],
                      origin=origin, chain=chain_meta)


def cmd_wait_chain(chain_id, timeout):
    """wait --chain: poll local chain state until done/failed/timeout."""
    if not chain_id or not ID_RE.match(chain_id):
        eprint("error: --chain must be a bp-YYYYMMDD-HHMMSS-xxxxxx id")
        return 2
    deadline = time.time() + timeout
    while time.time() < deadline:
        chain = scan_chain(chain_id)
        if chain is not None:
            agg = aggregate_local_chain(chain)
            if agg["chain_state"] in ("done", "failed"):
                print(json.dumps(agg, sort_keys=True))
                return 0 if agg["chain_state"] == "done" else 1
        time.sleep(5)
    print(json.dumps({"id": chain_id, "chain_state": "pending",
                      "error": "timed out after %ds" % timeout},
                     sort_keys=True))
    return 1


def result_state(job_id):
    """where a job stands, inferred from which spool dir holds its file.

    done (result in out/, returned parsed) / rejected / running
    (claimed, in processing/) / queued (still in in/) / unknown. the
    spool layout is the state machine; there is no separate registry.
    """
    for kind, state in (("out", "done"), ("rejected", "rejected"),
                        ("processing", "running"), ("in", "queued")):
        for directory in _kind_dirs(kind):
            path = os.path.join(directory, job_id + ".json")
            if os.path.exists(path):
                if state == "done":
                    with open(path, "r", encoding="utf-8") as f:
                        return "done", json.load(f)
                return state, None
    return "unknown", None


def cmd_result(job_id):
    """result: print the job's result json, or its state if not done yet."""
    if not job_id or not ID_RE.match(job_id):
        eprint("error: --id must be a bp-YYYYMMDD-HHMMSS-xxxxxx id")
        return 2
    state, result = result_state(job_id)
    if state == "done":
        print(json.dumps(result, sort_keys=True))
        return 0
    print(json.dumps({"id": job_id, "status": state, "result": None}, sort_keys=True))
    return 0


def cmd_wait(job_id, timeout):
    """wait: poll spool/out every 5s until done, rejected, or timeout.

    5s matches the hook poll cadence; faster polling learns nothing
    sooner. exit 0 only when a result landed; rejected/timeout exit 1
    with a pending/error body so callers can branch on it.
    """
    if not job_id or not ID_RE.match(job_id):
        eprint("error: --id must be a bp-YYYYMMDD-HHMMSS-xxxxxx id")
        return 2
    deadline = time.time() + timeout
    while time.time() < deadline:
        state, result = result_state(job_id)
        if state == "done":
            print(json.dumps(result, sort_keys=True))
            return 0
        if state == "rejected":
            print(json.dumps({"id": job_id, "status": "error",
                              "result": None,
                              "error": "event rejected by the worker"}, sort_keys=True))
            return 1
        time.sleep(5)
    print(json.dumps({"id": job_id, "status": "pending", "result": None,
                      "error": "timed out after %ds" % timeout}, sort_keys=True))
    return 1


def cmd_list(limit):
    """list: recent results from spool/out, newest first, summary fields only."""
    entries = []
    seen = set()
    files = []
    for spool_out in _kind_dirs("out"):
        try:
            files += [(spool_out, n) for n in os.listdir(spool_out)]
        except OSError:
            continue
    for spool_out, name in files:
        if not name.endswith(".json") or ".tmp." in name or name in seen:
            continue
        seen.add(name)
        path = os.path.join(spool_out, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                result = json.load(f)
            entries.append((os.path.getmtime(path), result))
        except Exception:
            continue
    entries.sort(key=lambda e: e[0], reverse=True)
    out = []
    for _, result in entries[:limit]:
        out.append({"id": result.get("id"),
                    "type": result.get("type"),
                    "status": result.get("status"),
                    "summary": result.get("summary"),
                    "finished_at": result.get("finished_at")})
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """redirect handler that refuses: api reads must not silently follow.

    a redirect from the api origin would mean the endpoint moved or is
    being intercepted; failing loudly beats reading json from wherever
    it points.
    """
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def api_get_json(path):
    """unauthenticated GET against the public api; parsed json or None.

    only the public reads (health, payload) go through here -- this
    helper holds no api credentials by design. http errors print to
    stderr and return None.
    """
    req = urllib.request.Request(BASE_URL + path, method="GET")
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace").strip()
        except Exception:
            detail = ""
        eprint("http %d %s" % (exc.code, detail))
        return None


def cmd_health():
    """health: public api health read (is the ec2 service up?)."""
    body = api_get_json("/health")
    if body is None:
        return 1
    print(json.dumps(body, sort_keys=True))
    return 0


def cmd_payload(event_id):
    """payload: public api payload read for one event id."""
    if not event_id:
        eprint("error: --id is required")
        return 2
    body = api_get_json("/api/bidipoqo/payload?id=" + event_id)
    if body is None:
        return 1
    print(json.dumps(body, sort_keys=True))
    return 0


def parse_opts(args, wanted):
    """minimal --flag value parser for the wanted flags.

    hand-rolled instead of argparse so unknown/extra args are ignored
    rather than fatal, and repeatable flags (--input) can be collected
    separately by the caller. last occurrence of a flag wins.
    """
    opts = {}
    i = 0
    while i < len(args):
        if args[i] in wanted and i + 1 < len(args):
            opts[args[i]] = args[i + 1]
            i += 2
        else:
            i += 1
    return opts


def main():
    """cli entry point: submit | continue | chain-status | publish-context | result | wait | list | health | payload.

    no/unknown command prints the module docstring (the usage contract)
    to stderr and exits 2.
    """
    if len(sys.argv) < 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd in ("submit", "continue"):
        opts = parse_opts(args, {"--text", "--ttl-seconds", "--text-file",
                                 "--type", "--export-path", "--origin",
                                 "--chain", "--turn-cap",
                                 "--deadline-seconds"})
        extra_inputs = [args[i + 1] for i, a in enumerate(args)
                        if a == "--input" and i + 1 < len(args)]
        try:
            ttl = int(opts.get("--ttl-seconds", "3600"))
            turn_cap = (int(opts["--turn-cap"])
                        if "--turn-cap" in opts else None)
            deadline_seconds = (int(opts["--deadline-seconds"])
                                if "--deadline-seconds" in opts else None)
        except ValueError:
            eprint("error: --ttl-seconds/--turn-cap/--deadline-seconds "
                   "must be integers")
            return 2
        if cmd == "continue" or "--chain" in opts:
            return cmd_continue(opts.get("--chain"), opts.get("--text"),
                                ttl_seconds=ttl)
        return cmd_submit(opts.get("--text"), ttl, extra_inputs,
                          opts.get("--text-file"),
                          job_type=opts.get("--type", "freeform"),
                          export_path=opts.get("--export-path"),
                          origin=opts.get("--origin", DEFAULT_ORIGIN),
                          turn_cap=turn_cap,
                          deadline_seconds=deadline_seconds)
    if cmd == "chain-status":
        opts = parse_opts(args, {"--chain", "--id"})
        return cmd_chain_status(opts.get("--chain") or opts.get("--id"))
    if cmd == "publish-context":
        opts = parse_opts(args, {"--name", "--file"})
        return cmd_publish_context(opts.get("--name"), opts.get("--file"))
    if cmd == "result":
        opts = parse_opts(args, {"--id"})
        return cmd_result(opts.get("--id"))
    if cmd == "wait":
        opts = parse_opts(args, {"--id", "--timeout", "--chain"})
        try:
            timeout = int(opts.get("--timeout", "300"))
        except ValueError:
            eprint("error: --timeout must be an integer")
            return 2
        if "--chain" in opts:
            return cmd_wait_chain(opts.get("--chain"), timeout)
        return cmd_wait(opts.get("--id"), timeout)
    if cmd == "list":
        opts = parse_opts(args, {"--limit"})
        try:
            limit = int(opts.get("--limit", "10"))
        except ValueError:
            eprint("error: --limit must be an integer")
            return 2
        return cmd_list(limit)
    if cmd == "health":
        return cmd_health()
    if cmd == "payload":
        opts = parse_opts(args, {"--id"})
        return cmd_payload(opts.get("--id"))
    eprint("error: unknown command: %s" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
