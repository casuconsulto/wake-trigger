#!/usr/bin/env python3
"""tests for hooks/reconcile.py (handler reconciliation phase 0).

run: python3 tests/test-reconcile.py

stub watchers in temp dirs; real spool/state untouched. covers
registry parse/validation, cmd-match (recycled pid), restart
budget window + alert dedupe + recovery, both kill switches,
requires_file skip, dry-run no-op, non-vm locality, health
computation definitions, and the wake-spool.sh alert wake path.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "reconcile", os.path.join(ROOT, "hooks", "reconcile.py"))
RC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RC)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS: %s" % name)
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, detail))


def write_stub(tmp, mode):
    """watcher stub: writes pidfile atomically, then sleeps or exits."""
    path = os.path.join(tmp, "stub-%s.py" % mode)
    body = (
        "import os, sys, time\n"
        "pid_file = sys.argv[1]\n"
        "tmp = pid_file + '.tmp.%d' % os.getpid()\n"
        "with open(tmp, 'w') as f:\n"
        "    f.write(str(os.getpid()) + '\\n')\n"
        "os.rename(tmp, pid_file)\n"
    )
    body += "time.sleep(30)\n" if mode == "sleep" else "sys.exit(1)\n"
    with open(path, "w") as f:
        f.write(body)
    return path


def handler(tmp, stub, **over):
    h = {
        "id": "bidipoqo",
        "chat_id": "test-chat",
        "origins": ["*"],
        "locality": "vm",
        "watcher": {
            "command": ["python3", stub, os.path.join(tmp, "w.pid")],
            "cwd": tmp,
            "env": {},
            "pid_file": os.path.join(tmp, "w.pid"),
            "log_file": os.path.join(tmp, "w.log"),
            "off_file": os.path.join(tmp, "w.off"),
            "off_env": "WAKE_BRIDGE_DAEMON",
            "cmd_match": ["stub-", "w.pid"],
        },
        "restart_budget": {"max_restarts": 5, "window_secs": 600},
    }
    for key, value in over.items():
        if key == "watcher":
            h["watcher"].update(value)
        else:
            h[key] = value
    return h


def kill_pidfile(tmp):
    pid = RC.read_pid(os.path.join(tmp, "w.pid"))
    if pid:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    return pid


def main():
    # registry parse + validation
    reg = RC.load_registry(os.path.join(ROOT, "hooks", "handlers.json"))
    check("registry: three handlers declared",
          [h["id"] for h in reg]
          == ["bidipoqo", "bownser-mention", "pair-terminal"]
          and reg[0]["restart_budget"] == {"max_restarts": 5, "window_secs": 600}
          and reg[2]["locality"] == "lenovo" and "watcher" not in reg[2]
          and all(h.get("spool") for h in reg))
    with tempfile.TemporaryDirectory() as tmp:
        bad = os.path.join(tmp, "bad.json")
        with open(bad, "w") as f:
            json.dump({"handlers": [{"id": "x", "watcher": {}}]}, f)
        try:
            RC.load_registry(bad)
            check("registry: watcher without command rejected", False)
        except ValueError:
            check("registry: watcher without command rejected", True)

    # budget window math
    now = 100000.0
    state = {"restarts": [now - 700, now - 10, now - 5], "alerted": False}
    exhausted, recent = RC.budget_exhausted(
        state, {"max_restarts": 2, "window_secs": 600}, now)
    check("budget: window prunes old restarts",
          exhausted and recent == [now - 10, now - 5])
    exhausted, _ = RC.budget_exhausted(
        state, {"max_restarts": 5, "window_secs": 600}, now)
    check("budget: under limit not exhausted", not exhausted)

    with tempfile.TemporaryDirectory() as tmp:
        state_dir = os.path.join(tmp, "state")
        stub = write_stub(tmp, "sleep")
        h = handler(tmp, stub)
        deadline = time.time() + 2

        # dry run: no start, no state
        healthy, alert = RC.reconcile_handler(
            h, state_dir, deadline, True, time.time())
        check("dry-run: no start, no state writes",
              not healthy and alert is None
              and not os.path.exists(os.path.join(tmp, "w.pid"))
              and not os.path.exists(state_dir))

        # live: starts watcher, healthy
        healthy, alert = RC.reconcile_handler(
            h, state_dir, time.time() + 2, False, time.time())
        check("reconcile: dead watcher started, healthy",
              healthy and alert is None
              and RC.watcher_alive(h["watcher"]))
        st = RC.load_state(state_dir, "bidipoqo")
        check("reconcile: restart recorded", len(st["restarts"]) == 1)

        # alive: no second restart
        healthy, _ = RC.reconcile_handler(
            h, state_dir, time.time() + 2, False, time.time())
        st = RC.load_state(state_dir, "bidipoqo")
        check("reconcile: alive watcher not restarted",
              healthy and len(st["restarts"]) == 1)

        # recycled pid: pidfile points at this test process,
        # cmdline does not match -> not healthy, restart happens
        kill_pidfile(tmp)
        time.sleep(0.1)
        with open(os.path.join(tmp, "w.pid"), "w") as f:
            f.write(str(os.getpid()) + "\n")
        check("cmd-match: recycled pid not alive",
              not RC.watcher_alive(h["watcher"]))
        healthy, _ = RC.reconcile_handler(
            h, state_dir, time.time() + 2, False, time.time())
        check("cmd-match: recycled pid triggers restart", healthy)
        kill_pidfile(tmp)
        time.sleep(0.1)

        # kill switch off-file: no restart, budget/alert reset
        with open(os.path.join(tmp, "w.off"), "w") as f:
            f.write("off\n")
        healthy, alert = RC.reconcile_handler(
            h, state_dir, time.time() + 2, False, time.time())
        st = RC.load_state(state_dir, "bidipoqo")
        check("kill switch off-file: stopped, state reset",
              not healthy and alert is None and st["restarts"] == [])
        os.unlink(os.path.join(tmp, "w.off"))

        # kill switch env
        os.environ["WAKE_BRIDGE_DAEMON"] = "off"
        try:
            healthy, alert = RC.reconcile_handler(
                h, state_dir, time.time() + 2, False, time.time())
        finally:
            del os.environ["WAKE_BRIDGE_DAEMON"]
        check("kill switch env: stopped, no budget consumed",
              not healthy and alert is None
              and RC.load_state(state_dir, "bidipoqo")["restarts"] == [])

        # requires_file missing: skip, no budget
        h_req = handler(tmp, stub,
                        watcher={"requires_file": os.path.join(tmp, "nope")})
        healthy, alert = RC.reconcile_handler(
            h_req, state_dir, time.time() + 2, False, time.time())
        check("requires_file missing: skip without budget",
              not healthy and alert is None
              and RC.load_state(state_dir, "bidipoqo")["restarts"] == [])

        # non-vm locality: never started, never alerted
        h_remote = handler(tmp, stub, locality="lenovo")
        healthy, alert = RC.reconcile_handler(
            h_remote, state_dir, time.time() + 2, False, time.time())
        check("locality non-vm: unreachable-is-normal",
              not healthy and alert is None)

    # crash loop: budget exhausts, alert once, recovery resets
    with tempfile.TemporaryDirectory() as tmp:
        state_dir = os.path.join(tmp, "state")
        stub = write_stub(tmp, "crash")
        h = handler(tmp, stub)
        alerts = 0
        for i in range(8):
            healthy, alert = RC.reconcile_handler(
                h, state_dir, time.time() + 0.3, False, time.time())
            if alert is not None:
                alerts += 1
                check("budget: alert payload shape",
                      alert["kind"] == "handler_alert"
                      and alert["handler"] == "bidipoqo"
                      and alert["restarts_in_window"] == 5)
            time.sleep(0.05)
        st = RC.load_state(state_dir, "bidipoqo")
        check("budget: 5 restarts then stop, alert exactly once",
              len(st["restarts"]) == 5 and alerts == 1 and st["alerted"],
              "restarts=%r alerts=%d" % (st["restarts"], alerts))
        # recovery: watcher becomes healthy -> alerted clears
        stub_ok = write_stub(tmp, "sleep")
        h_ok = handler(tmp, stub_ok)
        # budget still exhausted; simulate window passing by
        # clearing restarts as time would, then start succeeds
        st["restarts"] = []
        RC.save_state(state_dir, "bidipoqo", st)
        healthy, alert = RC.reconcile_handler(
            h_ok, state_dir, time.time() + 2, False, time.time())
        st = RC.load_state(state_dir, "bidipoqo")
        check("budget: recovery clears alert dedupe",
              healthy and alert is None and not st["alerted"])
        kill_pidfile(tmp)

    # health definitions: in/ age + waiting-on-needs, log-only
    with tempfile.TemporaryDirectory() as tmp:
        spool_in = os.path.join(tmp, "in")
        spool_out = os.path.join(tmp, "out")
        os.makedirs(spool_in)
        os.makedirs(spool_out)
        with open(os.path.join(spool_in, "bp-x.json"), "w") as f:
            json.dump({}, f)
        with open(os.path.join(spool_out, "bp-y.json"), "w") as f:
            json.dump({"details": {"done": False,
                                   "needs": {"deliver": {}},
                                   "chain": {"id": "bp-y", "turn": 1,
                                             "deadline_at": "2999-01-01T00:00:00Z"}}}, f)
        with open(os.path.join(spool_out, "bp-z.json"), "w") as f:
            json.dump({"details": {"done": True, "answer": "ok"}}, f)
        # completed chain: turn-1 needs + turn-2 done = history
        with open(os.path.join(spool_out, "bp-c1.json"), "w") as f:
            json.dump({"details": {"done": False, "needs": {"deliver": {}},
                                   "chain": {"id": "bp-c", "turn": 1}}}, f)
        with open(os.path.join(spool_out, "bp-c2.json"), "w") as f:
            json.dump({"details": {"done": True, "answer": "ok",
                                   "chain": {"id": "bp-c", "turn": 2}}}, f)
        # legacy needs without chain metadata: not a chain
        with open(os.path.join(spool_out, "bp-old.json"), "w") as f:
            json.dump({"details": {"done": False, "needs": {"deliver": {}}}}, f)
        h = {"health": {"spool_in": spool_in, "spool_out": spool_out}}
        health = RC.compute_health(h, time.time())
        check("health: in count + waiting-on-needs only",
              health["spool_in_count"] == 1
              and len(health["waiting_on_needs"]) == 1
              and health["waiting_on_needs"][0]["chain_id"] == "bp-y")

    # wake-spool.sh alert path: exhausted stub registry wakes
    # handler_alert instead of claiming/syncing that pass
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "home")
        for d in ("hooks/spool/bidipoqo/in", "hooks/spool/bidipoqo/processing",
                  "hooks/spool/bidipoqo/out", "hooks/state/wake-trigger",
                  "workspace/wake-trigger/hooks",
                  "workspace/wake-trigger/bridge"):
            os.makedirs(os.path.join(home, d))
        # copy reconciler + write stub registry under temp home
        import shutil
        shutil.copy(os.path.join(ROOT, "hooks", "reconcile.py"),
                    os.path.join(home, "workspace/wake-trigger/hooks/reconcile.py"))
        stub = write_stub(tmp, "crash")
        h = handler(tmp, stub)
        registry = os.path.join(home, "workspace/wake-trigger/hooks/handlers.json")
        with open(registry, "w") as f:
            json.dump({"handlers": [h]}, f)
        state_dir = os.path.join(home, "hooks/state/wake-trigger")
        # pre-exhaust the budget
        RC.save_state(state_dir, "bidipoqo",
                      {"restarts": [time.time()] * 5, "alerted": False})
        runtime = os.path.join(tmp, "runtime.sh")
        with open(runtime, "w") as f:
            f.write(
                "silent() { echo \"HATCH_HOOK_RESULT {\\\"decision\\\":\\\"silent\\\",\\\"reason\\\":\\\"$1\\\"}\"; }\n"
                "wake() { echo \"HATCH_HOOK_RESULT {\\\"decision\\\":\\\"wake\\\",\\\"reason\\\":\\\"$1\\\",\\\"payload\\\":$2}\"; }\n"
            )
        env = os.environ.copy()
        env.update({"HOME": home, "HATCH_HOOK_RUNTIME": runtime,
                    "HATCH_HOOK_DRY_RUN": "0", "WAKE_POLL_BLOCK_SECONDS": "0"})
        r = subprocess.run(
            ["bash", os.path.join(ROOT, "hooks", "wake-spool.sh")],
            capture_output=True, text=True, env=env)
        check("hook: budget exhaustion wakes handler_alert",
              '"decision":"wake"' in r.stdout
              and "handler_alert" in r.stdout,
              r.stdout.strip() + r.stderr.strip())
        # deduped: next pass silent (sync covers, no jobs)
        r = subprocess.run(
            ["bash", os.path.join(ROOT, "hooks", "wake-spool.sh")],
            capture_output=True, text=True, env=env)
        check("hook: alert deduped next pass",
              '"decision":"silent"' in r.stdout,
              r.stdout.strip() + r.stderr.strip())

    print("%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
