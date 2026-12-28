#!/usr/bin/env python3
"""reconcile.py — handler reconciliation, phase 0 (dec 14, 2026).

generalizes the supervisor_check() bodge that used to live in
wake-spool.sh: declared desired state in hooks/handlers.json
(read from the repo directly each pass — no manual mirror step),
observed state checked every wake-spool pass, reconciler acts on
the difference. startup is just the first pass. spec:
docs/handler-reconciliation.md (review amendments win).

phase 0 scope: the bridge daemon is the only handler. behavior is
identical to the old supervisor except:
  - pid liveness also cmd-matches /proc/<pid>/cmdline, so a
    recycled pid does not read as healthy;
  - restart budget: max_restarts per window_secs (5 / 600s). on
    exhaustion the reconciler stops restarting and emits one
    alert (deduped via state until the handler is healthy or
    declared stopped again) instead of restarting unbounded.
    no exponential backoff in phase 0: budget + alert is the only
    deviation from prior behavior.

kill switches, both preserved: watcher.off_file present, or the
watcher.off_env env var set to off. off means desired state is
stopped: no restart, no alert, no budget consumption, and any
alert dedupe state resets so a later re-enable starts clean.

stdout protocol for wake-spool.sh, one key=value per line:
  daemon_healthy=0|1     the bidipoqo handler's watcher liveness
                         (drives the reconciliation-sync cadence,
                         exactly as supervisor_check did)
  alert=<json>           present once per budget exhaustion;
                         payload kind handler_alert. the shell
                         wakes with it and exits, so that pass's
                         claim defers to the next invocation.

handling-health (spool in/ age, waiting-on-needs age vs chain
deadline) is computed and recorded in handler state at most once
a minute, log-only in phase 0: no backlog wakes until a later
phase. raw spool age is never used — processing/ and out/
accumulate by design.

env overrides (tests): WAKE_HANDLERS_REGISTRY (registry path),
WAKE_HANDLER_STATE_DIR (state dir), WAKE_RECONCILE_WAIT_MS
(total bounded-wait budget across handlers, default 300 — the
old supervisor's 12x25ms).
--dry-run: report only; no starts, no state writes, no alert.
never raises into the hook: any failure reads unhealthy and the
bridge sync covers, the pre-push behavior.
"""
import fcntl
import glob
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REGISTRY = os.path.join(HERE, "handlers.json")
DEFAULT_STATE_DIR = "~/hooks/state/wake-trigger"
HEALTH_INTERVAL_SECS = 60


def expand(path):
    return os.path.expanduser(path or "")


def load_registry(path):
    with open(path) as f:
        data = json.load(f)
    handlers = data.get("handlers")
    if not isinstance(handlers, list):
        raise ValueError("registry: handlers must be a list")
    for h in handlers:
        if not isinstance(h, dict) or not h.get("id"):
            raise ValueError("registry: handler missing id")
        w = h.get("watcher") or {}
        if h.get("locality", "vm") == "vm" and (
                not w.get("command") or not w.get("pid_file")):
            raise ValueError("registry: %s watcher needs command + pid_file" % h["id"])
    return handlers


def read_pid(pid_file):
    try:
        with open(expand(pid_file)) as f:
            pid = int(f.read().strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def cmdline_matches(pid, cmd_match):
    """every cmd_match substring must appear in /proc/<pid>/cmdline."""
    if not cmd_match:
        return True
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            raw = f.read()
    except OSError:
        return False
    cmdline = raw.replace(b"\0", b" ").decode("utf-8", "replace")
    return all(part in cmdline for part in cmd_match)


def watcher_alive(watcher):
    pid = read_pid(watcher.get("pid_file"))
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return cmdline_matches(pid, watcher.get("cmd_match") or [])


def kill_switched(watcher):
    off_env = watcher.get("off_env")
    if off_env and os.environ.get(off_env, "").lower() == "off":
        return True
    off_file = watcher.get("off_file")
    return bool(off_file and os.path.exists(expand(off_file)))


def state_path(state_dir, handler_id):
    return os.path.join(state_dir, "handler-%s.json" % handler_id)


def load_state(state_dir, handler_id):
    try:
        with open(state_path(state_dir, handler_id)) as f:
            state = json.load(f)
        if isinstance(state, dict):
            state.setdefault("restarts", [])
            state.setdefault("alerted", False)
            return state
    except (OSError, ValueError):
        pass
    return {"restarts": [], "alerted": False}


def save_state(state_dir, handler_id, state):
    """atomic write: tmp file then rename."""
    os.makedirs(state_dir, exist_ok=True)
    path = state_path(state_dir, handler_id)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(state, f, sort_keys=True)
        f.write("\n")
    os.rename(tmp, path)


def budget_exhausted(state, budget, now):
    window = float(budget.get("window_secs", 600))
    limit = int(budget.get("max_restarts", 5))
    recent = [t for t in state.get("restarts", []) if now - t < window]
    return len(recent) >= limit, recent


def start_watcher(watcher):
    command = [expand(part) if part.startswith("~") else part
               for part in watcher["command"]]
    env = dict(os.environ)
    for key, value in (watcher.get("env") or {}).items():
        env[key] = expand(value) if isinstance(value, str) else value
    log_file = expand(watcher.get("log_file") or "/dev/null")
    os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
    with open(log_file, "ab") as log:
        subprocess.Popen(
            command,
            cwd=expand(watcher.get("cwd")) or None,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            close_fds=True,
        )


def compute_health(handler, now):
    """log-only handling-health, per the amended definitions:
    oldest item sitting in spool in/, and waiting-on-needs chains
    (result done:false with needs) measured against their chain
    deadline — never raw spool age."""
    health = handler.get("health") or {}
    result = {"checked_at": now}
    spool_base = expand(handler.get("spool"))
    spool_in = expand(health.get("spool_in")) or (
        os.path.join(spool_base, "in") if spool_base else "")
    if spool_in and os.path.isdir(spool_in):
        ages = [now - os.path.getmtime(p)
                for p in glob.glob(os.path.join(spool_in, "*.json"))]
        result["spool_in_count"] = len(ages)
        result["spool_in_oldest_age_secs"] = round(max(ages), 1) if ages else None
    spool_out = expand(health.get("spool_out")) or (
        os.path.join(spool_base, "out") if spool_base else "")
    if spool_out and os.path.isdir(spool_out):
        # latest turn per chain decides: a turn-1 needs result whose
        # chain later completed is history, not waiting. legacy
        # results without chain metadata are not chains at all.
        latest = {}
        for path in glob.glob(os.path.join(spool_out, "*.json")):
            try:
                with open(path) as f:
                    details = (json.load(f) or {}).get("details") or {}
            except (OSError, ValueError):
                continue
            chain = details.get("chain") or {}
            chain_id, turn = chain.get("id"), chain.get("turn")
            if not chain_id or not isinstance(turn, int):
                continue
            if chain_id not in latest or turn > latest[chain_id][0]:
                latest[chain_id] = (turn, details, path, chain)
        waiting = []
        for chain_id, (turn, details, path, chain) in latest.items():
            if details.get("done") is False and details.get("needs"):
                waiting.append({
                    "chain_id": chain_id,
                    "turn": turn,
                    "result_age_secs": round(now - os.path.getmtime(path), 1),
                    "deadline_at": chain.get("deadline_at"),
                })
        result["waiting_on_needs"] = waiting
    return result


def reconcile_handler(handler, state_dir, wait_deadline, dry_run, now):
    """returns (healthy, alert_payload_or_None)."""
    watcher = handler.get("watcher") or {}
    handler_id = handler["id"]
    if handler.get("locality", "vm") != "vm" or not watcher:
        # phase 2: pair-terminal lives on the lenovo, ensure is
        # owned lenovo-side. unreachable-is-normal: no restart
        # budget burn, no alert; health (in/ age, waiting-on-needs)
        # is computed log-only like every handler's.
        if not dry_run:
            state = load_state(state_dir, handler_id)
            last_health = (state.get("health") or {}).get("checked_at", 0)
            if now - last_health >= HEALTH_INTERVAL_SECS:
                try:
                    state["health"] = compute_health(handler, now)
                    save_state(state_dir, handler_id, state)
                except Exception:
                    pass
        return False, None
    state = load_state(state_dir, handler_id)

    if kill_switched(watcher):
        if not dry_run and (state.get("alerted") or state.get("restarts")):
            save_state(state_dir, handler_id,
                       {"restarts": [], "alerted": False,
                        "health": state.get("health")})
        return False, None

    if watcher_alive(watcher):
        if not dry_run:
            dirty = False
            if state.get("alerted"):
                state["alerted"] = False
                dirty = True
            last_health = (state.get("health") or {}).get("checked_at", 0)
            if now - last_health >= HEALTH_INTERVAL_SECS:
                try:
                    state["health"] = compute_health(handler, now)
                    dirty = True
                except Exception:
                    pass
            if dirty:
                save_state(state_dir, handler_id, state)
        return True, None

    # dead. no requires_file = consumer not set up; the watcher
    # would exit instantly. skip without consuming budget (the
    # old supervisor's bridge-config check).
    requires = watcher.get("requires_file")
    if requires and not os.path.exists(expand(requires)):
        return False, None
    if dry_run:
        return False, None

    budget = handler.get("restart_budget") or {}
    exhausted, recent = budget_exhausted(state, budget, now)
    if exhausted:
        if state.get("alerted"):
            return False, None
        state["restarts"] = recent
        state["alerted"] = True
        save_state(state_dir, handler_id, state)
        return False, {
            "kind": "handler_alert",
            "handler": handler_id,
            "chat_id": handler.get("chat_id"),
            "reason": "restart budget exhausted: %d restarts in %ds, "
                      "watcher still dead; reconciler stopped "
                      "restarting it" % (len(recent),
                                         int(budget.get("window_secs", 600))),
            "restarts_in_window": len(recent),
            "window_secs": int(budget.get("window_secs", 600)),
            "pid_file": watcher.get("pid_file"),
            "log_file": watcher.get("log_file"),
            "off_file": watcher.get("off_file"),
        }

    # flock per handler so overlapping passes cannot double-start.
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, "handler-%s.lock" % handler_id)
    lock_f = open(lock_path, "a+")
    try:
        try:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return watcher_alive(watcher), None
        if watcher_alive(watcher):
            return True, None
        state["restarts"] = recent + [now]
        save_state(state_dir, handler_id, state)
        try:
            start_watcher(watcher)
        except Exception:
            return False, None
    finally:
        lock_f.close()

    # bounded wait, capped across handlers by wait_deadline, so a
    # crash-loop reads unhealthy (sync covers) this same pass.
    while time.time() < wait_deadline:
        if watcher_alive(watcher):
            break
        time.sleep(0.025)
    if watcher_alive(watcher):
        # recovery: alert dedupe resets the moment the watcher is
        # back, not on some later pass.
        if state.get("alerted"):
            state["alerted"] = False
            save_state(state_dir, handler_id, state)
        return True, None
    return False, None


def main(argv):
    dry_run = "--dry-run" in argv
    registry_path = os.environ.get("WAKE_HANDLERS_REGISTRY") or DEFAULT_REGISTRY
    state_dir = expand(os.environ.get("WAKE_HANDLER_STATE_DIR")
                       or DEFAULT_STATE_DIR)
    try:
        wait_ms = int(os.environ.get("WAKE_RECONCILE_WAIT_MS", "300"))
    except ValueError:
        wait_ms = 300
    now = time.time()
    wait_deadline = now + max(wait_ms, 0) / 1000.0
    daemon_healthy = 0
    alert = None
    try:
        handlers = load_registry(registry_path)
    except Exception:
        handlers = []
    for handler in handlers:
        try:
            healthy, payload = reconcile_handler(
                handler, state_dir, wait_deadline, dry_run, now)
        except Exception:
            healthy, payload = False, None
        if handler.get("id") == "bidipoqo" and healthy:
            daemon_healthy = 1
        if payload is not None and alert is None:
            alert = payload
    print("daemon_healthy=%d" % daemon_healthy)
    if alert is not None:
        print("alert=" + json.dumps(alert, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
