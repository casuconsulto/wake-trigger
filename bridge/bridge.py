#!/usr/bin/env python3
"""wake-trigger bridge — vm-side link between the hub api and the spool.

the spool lives on this vm (~/hooks/spool/<handler>/in|out) and the bidipoqo api
runs on the ec2 box, mounted under /bidipoqo on the general-purpose
api router (https://api.casuconsulto.click/bidipoqo) — neither can
see the other's filesystem. this script is the bridge: it pulls signed
events down from the api and pushes results back up, so the hook only
ever has to poll local files.

two modes, one set of internals (pull / chain-turn report / result
push), so the paths cannot drift:

  sync: one reconciliation pass. GET /api/bidipoqo/pending,
        atomic-write each event to ~/hooks/spool/<handler>/in/<id>.json, then
        POST /api/bidipoqo/claim {id}. report chain turns claimed
        locally (spool/processing events carrying manifest.chain) to
        /api/bidipoqo/chain-turn once per job id, so /status reads
        working while a continuation runs. then scan
        ~/hooks/spool/<handler>/out/ for result files whose content hash
        differs from ~/hooks/state/wake-trigger/bridge-uploaded and
        POST each to /api/bidipoqo/result {id, result, chain?,
        origin?}, recording the hash on success. hash-based re-post
        is the chaining fix: a chain turn's result can be updated,
        and exactly-once-per-id would silently drop chain progress.
        chain metadata is read off the signed processing event,
        mechanical, not worker-dependent.

  daemon: push transport phase 1 (dec 11, 2026). long-lived process
        holding GET /api/bidipoqo/bridge/events (sse, bridge token)
        open; on a `pending` frame it runs the same pull as sync, so
        api->spool latency is ~instant instead of a poll interval.
        a watcher thread polls the spool/out + spool/processing
        signature every 0.25s and runs report+push on change, so
        results post promptly without waiting for reconciliation.
        reconnects with backoff (1s doubling, cap 30s), refetches
        pending on every (re)connect, and treats 45s of sse silence
        as a dead connection (socket timeout; server heartbeats
        every 15s). supervised by the wake-spool hook pass (the
        bodge, oz's call): the pass checks the pidfile and restarts
        the daemon if it is gone. sync stays as the reconciliation
        fallback behind it — push replaces waiting, not state, and
        a dead daemon degrades to poll latency, never stuck.
        kill switch: WAKE_BRIDGE_DAEMON=off, or the state file
        ~/hooks/state/wake-trigger/bridge-daemon.off (the hook's
        env is not operator-controllable, the file is). either one
        stops the daemon and the supervisor will not restart it.

python3 stdlib only (urllib, fcntl). no deps, no secrets in the script:
the bridge token comes only from ~/.config/bidipoqo/bridge.json
(mode 600, {"token": "..."}), written when the service was set up. a
missing or unreadable config file is a clean no-op, exit 0.

failure behaviour: sync always exits 0, never raises, never slows
the hook. total budget ~10s; any error fails silent (stderr only).
a flock lockfile at ~/hooks/state/wake-trigger/bridge.lock
serializes work units: sync skips if another unit is running, the
daemon waits briefly for the lock instead. the daemon itself is
single-instance via its own flock + pidfile under the same state
dir; a second instance logs and exits 1.

usage: python3 bridge/bridge.py sync|daemon
env (test only): BRIDGE_BASE_URL overrides the api origin, e.g.
http://127.0.0.1:PORT against a local fake server.
env (daemon tuning): WAKE_BRIDGE_BACKOFF_INITIAL_SECONDS (1),
WAKE_BRIDGE_BACKOFF_CAP_SECONDS (30), WAKE_BRIDGE_WATCHDOG_SECONDS
(45), WAKE_BRIDGE_DAEMON=off (kill switch).
"""
import fcntl
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

DEFAULT_BASE_URL = "https://api.casuconsulto.click/bidipoqo"
CONFIG_PATH = "~/.config/bidipoqo/bridge.json"
STATE_DIR = "~/hooks/state/wake-trigger"
LOCK_FILE = "~/hooks/state/wake-trigger/bridge.lock"
UPLOADED_FILE = "~/hooks/state/wake-trigger/bridge-uploaded"
CHAIN_REPORTED_FILE = "~/hooks/state/wake-trigger/bridge-chain-reported"
DAEMON_LOCK_FILE = "~/hooks/state/wake-trigger/bridge-daemon.lock"
DAEMON_PID_FILE = "~/hooks/state/wake-trigger/bridge-daemon.pid"
DAEMON_OFF_FILE = "~/hooks/state/wake-trigger/bridge-daemon.off"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "hooks"))
import spool_layout  # noqa: E402

# per-handler spool dirs (phase 2 partition b): writers route by
# origin, readers scan every handler dir (+ legacy flat dirs).
def _kind_dirs(kind):
    return spool_layout.kind_dirs(kind, include_legacy=True)
REQUEST_TIMEOUT = 5
TOTAL_BUDGET_SECONDS = 10
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def eprint(*args):
    print(*args, file=sys.stderr)


def log(*args):
    """timestamped daemon log line to stderr (supervisor redirects to file)."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print("%s bridge-daemon:" % stamp, *args, file=sys.stderr, flush=True)


def base_url():
    """api origin: BRIDGE_BASE_URL override (tests only) or the ec2 api mount.

    the default already includes the /bidipoqo router mount; endpoint
    paths appended to it carry the app's own /api/bidipoqo prefix.
    """
    return os.environ.get("BRIDGE_BASE_URL", "").strip() or DEFAULT_BASE_URL


def load_token():
    """token from the config file only. None means no-op, not an error."""
    try:
        path = os.path.expanduser(CONFIG_PATH)
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        token = (cfg or {}).get("token", "")
        if isinstance(token, str) and token.strip():
            return token.strip()
    except Exception as exc:
        eprint("bridge: cannot read token config: %s" % exc)
    return None


def http_json(method, url, token, body=None, timeout=REQUEST_TIMEOUT):
    """one authenticated json request to the bidipoqo api.

    returns (status, parsed body). http and transport failures raise
    RuntimeError with the detail inline; callers treat any raise as
    fail-silent (stderr only, exit 0) because the bridge must never
    break or slow the hook poll that invokes it.
    """
    req = urllib.request.Request(url, method=method)
    req.add_header("Authorization", "Bearer " + token)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace").strip()
        except Exception:
            detail = ""
        raise RuntimeError("http %d %s %s" % (exc.code, method, detail))
    except urllib.error.URLError as exc:
        raise RuntimeError("request failed: %s" % exc)


def atomic_write_json(path, obj):
    """write json via temp file in the same dir, then rename into place.

    a pulled event must appear in spool/in whole or not at all: the hook
    claims whatever *.json it finds there on its next pass.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def load_uploaded(path):
    """result id -> content hash already pushed to the api.

    state lines are "<id> <sha256>". legacy lines are a bare id
    (exactly-once era): the hash is unknown, recorded as None, and
    the sync migrates them by recording the current file hash
    without re-posting -- existing results stay exactly-once, and
    only a later content change re-posts.
    """
    uploaded = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if not parts:
                    continue
                uploaded[parts[0]] = parts[1] if len(parts) > 1 else None
    return uploaded


def save_uploaded(path, uploaded):
    """rewrite the uploaded state atomically (id + hash per line)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        for result_id in sorted(uploaded):
            digest = uploaded[result_id]
            f.write("%s %s\n" % (result_id, digest) if digest
                    else result_id + "\n")
    os.replace(tmp, path)


def load_id_set(path):
    """append-only id set state file (chain-turn reports)."""
    ids = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            ids = {line.strip() for line in f if line.strip()}
    return ids


def event_chain_metadata(spool_processing, job_id):
    """{chain, origin} from the signed processing event, or {}.

    the manifest is signature-covered, so linkage read from it is
    mechanical fact, not worker self-report. a missing/malformed
    event yields {} and the result posts without metadata (the api
    falls back to result.details.chain).
    """
    path = os.path.join(spool_processing, job_id + ".json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            event = json.load(f)
        manifest = event.get("manifest") or {}
        meta = {}
        if isinstance(manifest.get("chain"), dict):
            meta["chain"] = manifest["chain"]
        if isinstance(manifest.get("origin"), str):
            meta["origin"] = manifest["origin"]
        return meta
    except Exception:
        return {}


@contextmanager
def work_lock(wait_seconds=0):
    """the bridge work flock: serializes sync and daemon work units.

    yields True when acquired. sync passes wait_seconds=0 (skip rather
    than queue -- the next pass retries); daemon work units wait
    briefly, because a skipped result post would wait for the next
    spool change or reconciliation. the lock file lives in the state
    dir; failure to open it yields False, never raises.
    """
    state_dir = os.path.expanduser(STATE_DIR)
    try:
        os.makedirs(state_dir, exist_ok=True)
        lock_f = open(os.path.expanduser(LOCK_FILE), "a+")
    except OSError as exc:
        eprint("bridge: cannot open lockfile: %s" % exc)
        yield False
        return
    acquired = False
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
            except OSError:
                pass
        lock_f.close()


# ------------------------------------------------------------ work phases
#
# the three phases both modes share. each takes the token and a
# monotonic deadline, logs failures to stderr, and never raises.
# pull returns False on a failed pending fetch (sync aborts the pass
# there, as it always has; the daemon just waits for the next frame).

def _remaining(deadline):
    """seconds left in a work unit's budget, floored at 0."""
    return max(0.0, deadline - time.monotonic())


def pull_pending(token, deadline):
    """fetch pending events, atomic-write each to spool/in, claim each.

    write-before-claim is deliberate: if the claim fails the event is
    already local and the next pull re-claims it, whereas claiming
    first could lose the event entirely. ids are checked against
    SAFE_ID before becoming filenames -- the api response is not
    trusted to name local files. returns False when the pending
    fetch itself failed or answered nonsense.
    """
    base = base_url().rstrip("/")
    handlers = spool_layout.load_handlers()
    try:
        if _remaining(deadline) <= 0:
            return False
        status, body = http_json(
            "GET", base + "/api/bidipoqo/pending", token,
            timeout=min(REQUEST_TIMEOUT, _remaining(deadline)))
        if status != 200 or not isinstance(body, dict) or not body.get("ok"):
            eprint("bridge: pending returned unexpected response: %r" % (body,))
            return False
        events = body.get("events") or []
        if not isinstance(events, list):
            eprint("bridge: pending events is not a list")
            return False
        for event in events:
            if _remaining(deadline) <= 0:
                break
            if not isinstance(event, dict):
                continue
            event_id = event.get("id")
            if not isinstance(event_id, str) or not SAFE_ID.match(event_id):
                eprint("bridge: skipping event with bad id: %r" % (event_id,))
                continue
            try:
                spool_in = spool_layout.in_dir_for_event(event, handlers)
                atomic_write_json(os.path.join(spool_in, event_id + ".json"), event)
            except OSError as exc:
                eprint("bridge: cannot write spool event %s: %s" % (event_id, exc))
                continue
            try:
                if _remaining(deadline) <= 0:
                    break
                http_json("POST", base + "/api/bidipoqo/claim", token,
                          {"id": event_id},
                          timeout=min(REQUEST_TIMEOUT, _remaining(deadline)))
            except Exception as exc:
                # event is already in the spool; the next pull will
                # see it as pending again and re-claim. not fatal.
                eprint("bridge: claim failed for %s: %s" % (event_id, exc))
        return True
    except Exception as exc:
        eprint("bridge: pending sync failed: %s" % exc)
        return False


def report_chain_turns(token, deadline):
    """report chain turns claimed locally, once per job id.

    without this, /status reads waiting-on-needs (the previous turn's
    result) while a continuation runs; with it, working. reported ids
    persist in bridge-chain-reported so each turn reports once across
    sync runs, daemon restarts, and both modes racing.
    """
    base = base_url().rstrip("/")
    state_dir = os.path.expanduser(STATE_DIR)
    try:
        reported_path = os.path.expanduser(CHAIN_REPORTED_FILE)
        reported = load_id_set(reported_path)
        for spool_processing in _kind_dirs("processing"):
          if os.path.isdir(spool_processing):
            for name in sorted(os.listdir(spool_processing)):
                if _remaining(deadline) <= 0:
                    break
                if not name.endswith(".json") or ".tmp." in name:
                    continue
                job_id = name[:-len(".json")]
                if not SAFE_ID.match(job_id) or job_id in reported:
                    continue
                meta = event_chain_metadata(spool_processing, job_id)
                if "chain" not in meta:
                    continue
                try:
                    status, _body = http_json(
                        "POST", base + "/api/bidipoqo/chain-turn", token,
                        dict({"id": job_id}, **meta),
                        timeout=min(REQUEST_TIMEOUT, _remaining(deadline)))
                except Exception as exc:
                    eprint("bridge: chain-turn report failed for %s: %s"
                           % (job_id, exc))
                    continue
                if status != 200:
                    eprint("bridge: chain-turn report for %s returned %d"
                           % (job_id, status))
                    continue
                try:
                    os.makedirs(state_dir, exist_ok=True)
                    with open(reported_path, "a", encoding="utf-8") as f:
                        f.write(job_id + "\n")
                    reported.add(job_id)
                except OSError as exc:
                    eprint("bridge: cannot record chain report for %s: %s"
                           % (job_id, exc))
    except Exception as exc:
        eprint("bridge: chain-turn sync failed: %s" % exc)


def push_results(token, deadline):
    """post spool/out results whose content changed since last upload.

    the hash is recorded only after a 200, so a failed upload retries
    on the next work unit instead of being marked done. legacy
    bare-id state lines migrate by recording the current hash without
    re-posting (see load_uploaded).
    """
    base = base_url().rstrip("/")
    uploaded_path = os.path.expanduser(UPLOADED_FILE)
    try:
        uploaded = load_uploaded(uploaded_path)
        dirty_state = False
        seen_ids = set()
        for spool_out in _kind_dirs("out"):
         if not os.path.isdir(spool_out):
            continue
         for name in sorted(os.listdir(spool_out)):
             if _remaining(deadline) <= 0:
                 break
             if not name.endswith(".json") or ".tmp." in name:
                 continue
             result_id = name[:-len(".json")]
             if not SAFE_ID.match(result_id):
                 continue
             path = os.path.join(spool_out, name)
             try:
                 with open(path, "rb") as f:
                     raw = f.read()
                 digest = hashlib.sha256(raw).hexdigest()
                 result = json.loads(raw.decode("utf-8"))
             except Exception as exc:
                 eprint("bridge: cannot read result %s: %s" % (name, exc))
                 continue
             known = uploaded.get(result_id, False)
             if known == digest:
                 continue
             if known is None:
                 # legacy exactly-once line: migrate by recording the
                 # current hash without re-posting.
                 uploaded[result_id] = digest
                 dirty_state = True
                 continue
             meta = {}
             for _proc in _kind_dirs("processing"):
                 meta = event_chain_metadata(_proc, result_id)
                 if meta:
                     break
             try:
                 status, _body = http_json(
                     "POST", base + "/api/bidipoqo/result", token,
                     dict({"id": result_id, "result": result}, **meta),
                     timeout=min(REQUEST_TIMEOUT, _remaining(deadline)))
             except Exception as exc:
                 eprint("bridge: result upload failed for %s: %s" % (result_id, exc))
                 continue
             if status != 200:
                 eprint("bridge: result upload for %s returned %d" % (result_id, status))
                 continue
             uploaded[result_id] = digest
             dirty_state = True
        if dirty_state:
            try:
                save_uploaded(uploaded_path, uploaded)
            except OSError as exc:
                eprint("bridge: cannot record uploads: %s" % exc)
    except Exception as exc:
        eprint("bridge: result sync failed: %s" % exc)


def run_work(token, phases, budget=TOTAL_BUDGET_SECONDS):
    """run named phases under the work lock with one shared deadline.

    phases is a subset of ("pull", "report", "push") in run order.
    returns True when the lock was acquired and phases ran. a failed
    pull does not stop report/push here -- that abort is sync's
    historical pass shape, preserved in cmd_sync; daemon work units
    want each phase independent.
    """
    with work_lock(wait_seconds=5) as acquired:
        if not acquired:
            eprint("bridge: work lock busy, skipping %s" % ",".join(phases))
            return False
        deadline = time.monotonic() + budget
        for phase in phases:
            if phase == "pull":
                pull_pending(token, deadline)
            elif phase == "report":
                report_chain_turns(token, deadline)
            elif phase == "push":
                push_results(token, deadline)
        return True


def cmd_sync():
    """one reconciliation sync run: pull, report, push. always returns 0.

    guards, in order: no token configured is a clean no-op (the web
    path simply is not set up); a non-blocking flock means a
    concurrent work unit skips rather than queues, since the next
    pass retries anyway. the whole run shares one ~10s deadline so
    it can never stall the hook. a failed pull aborts the pass
    before report/push, the historical shape: if the api is
    unreachable, posting results would fail too.
    """
    token = load_token()
    if not token:
        # no config yet (operator has not written one) — clean no-op.
        return 0
    with work_lock(wait_seconds=0) as acquired:
        if not acquired:
            # another work unit is running — skip, do not queue.
            return 0
        deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
        if not pull_pending(token, deadline):
            return 0
        report_chain_turns(token, deadline)
        push_results(token, deadline)
    return 0


# ------------------------------------------------------------------ daemon

class DaemonStop(Exception):
    """raised by the SIGTERM/SIGINT handler to break blocking reads."""


def kill_switch_off():
    """true when the daemon must not run: env or state-file kill switch.

    WAKE_BRIDGE_DAEMON=off is the documented switch; the state file
    exists because the hook process env is not operator-controllable,
    and fallback testing needs a switch that works live. the
    wake-spool supervisor checks both before starting the daemon,
    and the daemon checks both while running.
    """
    if os.environ.get("WAKE_BRIDGE_DAEMON", "").strip().lower() == "off":
        return True
    return os.path.exists(os.path.expanduser(DAEMON_OFF_FILE))


def _env_seconds(name, default):
    """positive float env knob with fallback; malformed never widens."""
    try:
        value = float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def parse_sse(lines):
    """parse sse frames from an iterable of text lines.

    yields (event, data) per frame; comments (heartbeats) and
    unknown fields are dropped, multi-line data joins with newlines,
    a frame with no event field defaults to "message" per spec.
    pure and lazy, so it can wrap a socket readline iterator and be
    unit-tested with a list.
    """
    event = "message"
    data_lines = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event, "\n".join(data_lines)
            event = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            event = value
        elif field == "data":
            data_lines.append(value)
        # id:/retry:/unknown fields: ignored, replay is by refetch
    if data_lines:
        yield event, "\n".join(data_lines)


def spool_signature():
    """cheap change signature over spool/out + spool/processing.

    (name, mtime_ns, size) per json file. the watcher compares every
    0.25s; a new result or a newly-claimed continuation changes it
    and triggers report+push. spool/in is deliberately not watched:
    the daemon itself writes there on pull, and the hook's own
    blocking poll notices those.
    """
    entries = []
    for path in _kind_dirs("out") + _kind_dirs("processing"):
        directory = path
        try:
            names = os.listdir(path)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".json") or ".tmp." in name:
                continue
            try:
                st = os.stat(os.path.join(path, name))
            except OSError:
                continue
            entries.append((directory, name, st.st_mtime_ns, st.st_size))
    return tuple(sorted(entries))


def _write_pidfile():
    """record our pid for the supervisor, atomically."""
    path = os.path.expanduser(DAEMON_PID_FILE)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("%d\n" % os.getpid())
    os.replace(tmp, path)


def _clear_pidfile():
    """remove the pidfile on clean exit, only if it still names us."""
    path = os.path.expanduser(DAEMON_PID_FILE)
    try:
        with open(path, "r", encoding="utf-8") as f:
            if f.read().strip() != str(os.getpid()):
                return
        os.unlink(path)
    except OSError:
        pass


def cmd_daemon():
    """long-lived push daemon: sse pending frames in, spool results out.

    single-instance via flock held for the process lifetime (a second
    instance logs and exits 1; the supervisor only starts one when
    the pidfile looks dead, so this is a race guard, not the norm).
    main thread owns the sse connection; a watcher thread owns
    spool-change report+push. both run work units under the shared
    work lock. SIGTERM/SIGINT raise DaemonStop in the main thread to
    break the blocking socket read; the pidfile is removed on clean
    exit. returns 0 on kill-switch/no-token/clean stop, 1 when
    another instance already holds the lock.
    """
    if kill_switch_off():
        log("kill switch off, not starting")
        return 0
    token = load_token()
    if not token:
        log("no bridge token configured, not starting")
        return 0
    state_dir = os.path.expanduser(STATE_DIR)
    os.makedirs(state_dir, exist_ok=True)
    try:
        lock_f = open(os.path.expanduser(DAEMON_LOCK_FILE), "a+")
    except OSError as exc:
        log("cannot open daemon lockfile: %s" % exc)
        return 1
    try:
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another bridge daemon already running, refusing to start")
        lock_f.close()
        return 1

    stop = threading.Event()
    current = {"response": None}

    def _signal_handler(signum, _frame):
        stop.set()
        raise DaemonStop()

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    def watcher():
        """spool-change thread: report+push promptly, watch kill switch."""
        signature = spool_signature()
        # catch anything that landed while the daemon was down
        run_work(token, ("report", "push"))
        while not stop.wait(0.25):
            if kill_switch_off():
                log("kill switch off, stopping")
                stop.set()
                resp = current.get("response")
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                return
            new_signature = spool_signature()
            if new_signature != signature:
                signature = new_signature
                run_work(token, ("report", "push"))

    _write_pidfile()
    log("starting pid %d, base %s" % (os.getpid(), base_url()))
    watch_thread = threading.Thread(target=watcher, daemon=True,
                                    name="bridge-spool-watcher")
    watch_thread.start()

    backoff_initial = _env_seconds("WAKE_BRIDGE_BACKOFF_INITIAL_SECONDS", 1)
    backoff_cap = _env_seconds("WAKE_BRIDGE_BACKOFF_CAP_SECONDS", 30)
    watchdog = _env_seconds("WAKE_BRIDGE_WATCHDOG_SECONDS", 45)
    backoff = backoff_initial
    try:
        while not stop.is_set():
            if kill_switch_off():
                log("kill switch off, stopping")
                break
            try:
                url = base_url().rstrip("/") + "/api/bidipoqo/bridge/events"
                req = urllib.request.Request(url, method="GET")
                req.add_header("Authorization", "Bearer " + token)
                req.add_header("Accept", "text/event-stream")
                # socket timeout is the watchdog: server heartbeats
                # every 15s, so 45s of silence means a dead
                # connection, and the read raises into reconnect.
                resp = urllib.request.urlopen(req, timeout=watchdog)
                current["response"] = resp
                try:
                    log("sse connected")
                    backoff = backoff_initial
                    # refetch on (re)connect before reading frames:
                    # anything stored during the gap is pulled now,
                    # backlog frames then dedupe against claim state.
                    run_work(token, ("pull", "report", "push"))
                    lines = (raw.decode("utf-8", "replace")
                             for raw in iter(resp.readline, b""))
                    for event, data in parse_sse(lines):
                        if stop.is_set():
                            break
                        if event == "pending":
                            run_work(token, ("pull",))
                    if not stop.is_set():
                        log("sse stream ended, reconnecting")
                finally:
                    current["response"] = None
                    try:
                        resp.close()
                    except Exception:
                        pass
            except DaemonStop:
                raise
            except Exception as exc:
                if not stop.is_set():
                    log("sse error: %s; reconnecting in %.1fs" % (exc, backoff))
            if stop.wait(backoff):
                break
            backoff = min(backoff_cap, backoff * 2)
    except DaemonStop:
        log("signal received, stopping")
    finally:
        stop.set()
        watch_thread.join(timeout=2)
        _clear_pidfile()
        lock_f.close()
        log("stopped")
    return 0


def main():
    """cli entry point: `sync` (reconciliation) or `daemon` (push).

    a usage error returns 0: sync runs inside hook passes, and
    nothing about the bridge may ever break that poll. daemon
    unexpected failures return 1 so the supervisor's restart is
    visibly a restart in the log.
    """
    if len(sys.argv) != 2 or sys.argv[1] not in ("sync", "daemon"):
        eprint("usage: bridge.py sync|daemon")
        return 0
    try:
        if sys.argv[1] == "daemon":
            return cmd_daemon()
        return cmd_sync()
    except Exception as exc:
        eprint("bridge: unexpected failure: %s" % exc)
        return 1 if sys.argv[1] == "daemon" else 0


if __name__ == "__main__":
    sys.exit(main())
