#!/usr/bin/env python3
"""tests for the wake-trigger bridge (bridge/bridge.py). run: python3 tests/test-bridge.py

spins up a tiny local fake hub server implementing
/api/bidipoqo/pending, /claim and /result, and drives bridge.py sync
against it with BRIDGE_BASE_URL. all state is in temp dirs; the real
~/hooks/spool/ and ~/.config/bidipoqo/ are not touched.
"""
import fcntl
import functools
import http.server
import importlib.util
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE = os.path.join(ROOT, "bridge", "bridge.py")
TOKEN = "test-bridge-token"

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


class FakeHub(http.server.BaseHTTPRequestHandler):
    """local stand-in for the bidipoqo api: pending/claim/result + sse.

    state is a class attribute swapped per scenario ({events, claims,
    results, chain_turns, sse_queues, sse_connections, sse_drop});
    auth is checked exactly like the real bridge endpoints (Bearer
    token) so the wrong-token path is real. the sse handler registers
    a queue per connection; the test pushes pending frames into every
    queue, and sse_drop closes current connections to exercise the
    daemon's reconnect + refetch.
    """
    state = None  # set per test, see main()

    def log_message(self, *args):
        pass

    def _auth_ok(self):
        return self.headers.get("Authorization") == "Bearer " + TOKEN

    def _send(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/bidipoqo/bridge/events":
            return self._sse()
        if self.path != "/api/bidipoqo/pending":
            return self._send(404, {"ok": False, "error": "not found"})
        if not self._auth_ok():
            return self._send(401, {"ok": False, "error": "unauthorized"})
        return self._send(200, {"ok": True, "events": list(self.state["events"])})

    def _sse(self):
        """sse stream: connected comment, test-pushed frames, heartbeats."""
        if not self._auth_ok():
            return self._send(401, {"ok": False, "error": "unauthorized"})
        frames = queue.Queue()
        self.state["sse_queues"].append(frames)
        self.state["sse_connections"] += 1
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not self.state["sse_drop"]:
                try:
                    frame = frames.get(timeout=0.2)
                    self.wfile.write(frame.encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if frames in self.state["sse_queues"]:
                self.state["sse_queues"].remove(frames)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception:
            body = {}
        if not self._auth_ok():
            return self._send(401, {"ok": False, "error": "unauthorized"})
        if self.path == "/api/bidipoqo/claim":
            self.state["claims"].append(body.get("id"))
            return self._send(200, {"ok": True})
        if self.path == "/api/bidipoqo/chain-turn":
            self.state["chain_turns"].append(body)
            return self._send(200, {"ok": True})
        if self.path == "/api/bidipoqo/result":
            self.state["results"].append(body)
            return self._send(200, {"ok": True})
        return self._send(404, {"ok": False, "error": "not found"})


def run_bridge(env):
    """run bridge.py sync as a subprocess with a controlled environment."""
    return subprocess.run([sys.executable, BRIDGE, "sync"],
                          capture_output=True, text=True, env=env)


def write_config(home, token):
    """write a bridge token config (mode 600) under a temp HOME."""
    cfg_dir = os.path.join(home, ".config", "bidipoqo")
    os.makedirs(cfg_dir, exist_ok=True)
    path = os.path.join(cfg_dir, "bridge.json")
    with open(path, "w") as f:
        json.dump({"token": token}, f)
    os.chmod(path, 0o600)


def main():
    """run the suite against the fake hub with HOME pointed at a temp dir.

    covers the fail-silent contract (no config, no token, wrong token,
    locked -- all exit 0 and move nothing) plus the round trip: event
    pulled+claimed, result posted exactly once across two syncs.
    """
    with tempfile.TemporaryDirectory() as tmp:
        home = os.path.join(tmp, "home")
        for d in ("hooks/spool/bidipoqo/in", "hooks/spool/bidipoqo/out", "hooks/spool/bidipoqo/processing",
                  "hooks/state/wake-trigger"):
            os.makedirs(os.path.join(home, d))
        state = {"events": [], "claims": [], "results": [], "chain_turns": [],
                 "sse_queues": [], "sse_connections": 0, "sse_drop": False}
        FakeHub.state = state
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHub)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        base_env = os.environ.copy()
        base_env["HOME"] = home
        base_env["BRIDGE_BASE_URL"] = "http://127.0.0.1:%d" % port

        # 1. no config file at all: clean no-op, exit 0, nothing happens
        r = run_bridge(base_env)
        check("no config: exit 0, no spool files",
              r.returncode == 0 and not os.listdir(os.path.join(home, "hooks/spool/bidipoqo/in"))
              and state["claims"] == [] and state["results"] == [],
              r.stdout + r.stderr)

        # 2. config exists but no token: same clean no-op
        cfg_dir = os.path.join(home, ".config", "bidipoqo")
        os.makedirs(cfg_dir, exist_ok=True)
        with open(os.path.join(cfg_dir, "bridge.json"), "w") as f:
            json.dump({}, f)
        r = run_bridge(base_env)
        check("config without token: exit 0, no spool files",
              r.returncode == 0 and not os.listdir(os.path.join(home, "hooks/spool/bidipoqo/in")),
              r.stdout + r.stderr)

        # 3. wrong token: server 401s, bridge exits 0, nothing written
        write_config(home, "wrong-token")
        state["events"] = [{"id": "wt-bridge-001", "type": "freeform",
                            "payload_url": "https://example.invalid/x.json"}]
        r = run_bridge(base_env)
        check("wrong token: exit 0, event not pulled",
              r.returncode == 0 and not os.listdir(os.path.join(home, "hooks/spool/bidipoqo/in"))
              and state["claims"] == [],
              r.stdout + r.stderr)

        # 4. round trip: pending event lands in spool/in and is claimed
        write_config(home, TOKEN)
        r = run_bridge(base_env)
        event_path = os.path.join(home, "hooks/spool/bidipoqo/in/wt-bridge-001.json")
        event = None
        if os.path.exists(event_path):
            with open(event_path) as f:
                event = json.load(f)
        check("round trip: event written to spool/in, claimed",
              r.returncode == 0 and event is not None
              and event.get("type") == "freeform"
              and state["claims"] == ["wt-bridge-001"],
              r.stdout + r.stderr)

        # 4b. pull routing (phase 2): origin pair-terminal lands in
        # the pair handler dir, not the default
        state["events"] = [{"id": "wt-bridge-pair", "type": "freeform",
                            "payload_url": "https://example.invalid/x.json",
                            "manifest": {"origin": "pair-terminal"}}]
        r = run_bridge(base_env)
        check("pull routing: pair-terminal origin -> pair dir",
              r.returncode == 0 and os.path.exists(os.path.join(
                  home, "hooks/spool/pair-terminal/in/wt-bridge-pair.json"))
              and not os.path.exists(os.path.join(
                  home, "hooks/spool/bidipoqo/in/wt-bridge-pair.json")),
              r.stdout + r.stderr)
        state["events"] = []

        # 5. result upload: a result in spool/out is posted once, then
        # marked uploaded and never re-posted
        result = {"id": "wt-bridge-001", "type": "freeform", "status": "ok",
                  "summary": "done: replied with a one-sentence hello",
                  "details": {}, "extra_outputs": []}
        with open(os.path.join(home, "hooks/spool/bidipoqo/out/wt-bridge-001.json"), "w") as f:
            json.dump(result, f)
        r = run_bridge(base_env)
        uploaded_path = os.path.join(home, "hooks/state/wake-trigger/bridge-uploaded")
        uploaded = ""
        if os.path.exists(uploaded_path):
            with open(uploaded_path) as f:
                uploaded = f.read()
        check("result upload: posted once, id recorded",
              r.returncode == 0 and len(state["results"]) == 1
              and state["results"][0].get("id") == "wt-bridge-001"
              and state["results"][0].get("result") == result
              and "wt-bridge-001" in uploaded,
              r.stdout + r.stderr)
        r = run_bridge(base_env)
        check("result upload: second sync does not re-post",
              r.returncode == 0 and len(state["results"]) == 1,
              r.stdout + r.stderr)

        # 5b. changed result content re-posts (chain progress); the
        # hash state then dedupes the new content too
        result2 = dict(result, summary="done: updated turn result",
                       details={"done": True, "answer": "v2"})
        with open(os.path.join(home, "hooks/spool/bidipoqo/out/wt-bridge-001.json"), "w") as f:
            json.dump(result2, f)
        r = run_bridge(base_env)
        check("changed result: re-posted on hash change",
              r.returncode == 0 and len(state["results"]) == 2
              and state["results"][1].get("result") == result2,
              r.stdout + r.stderr)
        r = run_bridge(base_env)
        check("changed result: new content deduped after re-post",
              r.returncode == 0 and len(state["results"]) == 2,
              r.stdout + r.stderr)

        # 5c. legacy uploaded line (bare id) migrates without re-post,
        # then a later change still re-posts
        legacy = {"id": "wt-bridge-legacy", "type": "freeform",
                  "status": "ok", "summary": "old", "details": {},
                  "extra_outputs": []}
        with open(os.path.join(home, "hooks/spool/bidipoqo/out/wt-bridge-legacy.json"), "w") as f:
            json.dump(legacy, f)
        with open(uploaded_path, "a") as f:
            f.write("wt-bridge-legacy\n")
        before = len(state["results"])
        r = run_bridge(base_env)
        check("legacy uploaded id: migrated, not re-posted",
              r.returncode == 0 and len(state["results"]) == before,
              r.stdout + r.stderr)
        legacy2 = dict(legacy, summary="old but updated")
        with open(os.path.join(home, "hooks/spool/bidipoqo/out/wt-bridge-legacy.json"), "w") as f:
            json.dump(legacy2, f)
        r = run_bridge(base_env)
        check("legacy uploaded id: later change re-posts",
              r.returncode == 0 and len(state["results"]) == before + 1
              and state["results"][-1].get("result") == legacy2,
              r.stdout + r.stderr)

        # 5d. chain metadata enriched from the signed processing
        # event; chain turn reported once
        chain = {"id": "bp-20261212-010000-abc123", "turn": 2,
                 "parent_id": "bp-20261212-010000-abc123", "turn_cap": 3}
        with open(os.path.join(
                home, "hooks/spool/bidipoqo/processing/bp-20261212-020000-def456.json"), "w") as f:
            json.dump({"id": "bp-20261212-020000-def456", "type": "freeform",
                       "manifest": {"inputs": [], "outputs": [],
                                    "origin": "hardchats", "chain": chain}}, f)
        r = run_bridge(base_env)
        check("chain turn reported with chain + origin",
              r.returncode == 0 and len(state["chain_turns"]) == 1
              and state["chain_turns"][0].get("chain") == chain
              and state["chain_turns"][0].get("origin") == "hardchats",
              r.stdout + r.stderr)
        r = run_bridge(base_env)
        check("chain turn report deduped",
              r.returncode == 0 and len(state["chain_turns"]) == 1,
              r.stdout + r.stderr)
        cont_result = {"id": "bp-20261212-020000-def456", "type": "freeform",
                       "status": "ok", "summary": "done",
                       "details": {"done": True, "answer": "final"},
                       "extra_outputs": []}
        with open(os.path.join(
                home, "hooks/spool/bidipoqo/out/bp-20261212-020000-def456.json"), "w") as f:
            json.dump(cont_result, f)
        r = run_bridge(base_env)
        check("result post enriched with chain + origin from event",
              r.returncode == 0
              and state["results"][-1].get("chain") == chain
              and state["results"][-1].get("origin") == "hardchats",
              r.stdout + r.stderr)

        # 6. locked: another sync holds the flock, this one skips cleanly
        lock_path = os.path.join(home, "hooks/state/wake-trigger/bridge.lock")
        state["events"] = [{"id": "wt-bridge-002", "type": "freeform"}]
        with open(lock_path, "a+") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = run_bridge(base_env)
            check("locked: exit 0, event not pulled while locked",
                  r.returncode == 0
                  and not os.path.exists(os.path.join(home, "hooks/spool/bidipoqo/in/wt-bridge-002.json"))
                  and "wt-bridge-002" not in state["claims"],
                  r.stdout + r.stderr)
            fcntl.flock(lock_f, fcntl.LOCK_UN)

        # 6b. sse parse unit: comments dropped, multi-line data joined
        spec = importlib.util.spec_from_file_location("bridge_mod", BRIDGE)
        bridge_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge_mod)
        frames = list(bridge_mod.parse_sse([
            ": connected\n", "\n",
            "event: pending\n", 'data: {"id": "a"}\n', "\n",
            ": heartbeat\n", "\n",
            "data: line1\n", "data: line2\n", "\n",
        ]))
        check("parse_sse: frames, comments, multi-line data",
              frames == [("pending", '{"id": "a"}'),
                         ("message", "line1\nline2")],
              repr(frames))

        # 6c. daemon: sse pending pulls+claims, spool change pushes
        # result, single-instance refusal, reconnect refetch,
        # kill switches, clean sigterm
        def wait_for(predicate, timeout=6):
            deadline = time.time() + timeout
            while time.time() < deadline:
                if predicate():
                    return True
                time.sleep(0.05)
            return predicate()

        daemon_env = dict(base_env)
        daemon_env["WAKE_BRIDGE_BACKOFF_INITIAL_SECONDS"] = "0.2"
        daemon_env["WAKE_BRIDGE_BACKOFF_CAP_SECONDS"] = "1"
        daemon_env["WAKE_BRIDGE_WATCHDOG_SECONDS"] = "5"
        state_dir = os.path.join(home, "hooks/state/wake-trigger")
        pidfile = os.path.join(state_dir, "bridge-daemon.pid")
        daemon = subprocess.Popen(
            [sys.executable, BRIDGE, "daemon"], env=daemon_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            check("daemon: pidfile + sse connected",
                  wait_for(lambda: os.path.exists(pidfile)
                           and state["sse_connections"] >= 1))
            state["events"] = [{"id": "wt-daemon-001", "type": "freeform"}]
            for frames_q in list(state["sse_queues"]):
                frames_q.put('event: pending\ndata: {"id": "wt-daemon-001"}\n\n')
            check("daemon: pending frame pulls event + claims",
                  wait_for(lambda: os.path.exists(
                      os.path.join(home, "hooks/spool/bidipoqo/in/wt-daemon-001.json"))
                      and "wt-daemon-001" in state["claims"]))
            dresult = {"id": "wt-daemon-001", "type": "freeform",
                       "status": "ok", "summary": "done", "details": {},
                       "extra_outputs": []}
            with open(os.path.join(
                    home, "hooks/spool/bidipoqo/out/wt-daemon-001.json"), "w") as f:
                json.dump(dresult, f)
            check("daemon: spool/out change posts result without sync",
                  wait_for(lambda: any(
                      r.get("id") == "wt-daemon-001"
                      for r in state["results"])))
            second = subprocess.run(
                [sys.executable, BRIDGE, "daemon"], env=daemon_env,
                capture_output=True, text=True, timeout=10)
            check("daemon: second instance refused",
                  second.returncode == 1
                  and "already running" in second.stderr,
                  second.stdout + second.stderr)
            off_env = dict(daemon_env, WAKE_BRIDGE_DAEMON="off")
            r = subprocess.run([sys.executable, BRIDGE, "daemon"],
                               env=off_env, capture_output=True, text=True,
                               timeout=10)
            check("daemon: env kill switch exits 0",
                  r.returncode == 0 and "kill switch" in r.stderr,
                  r.stdout + r.stderr)
            # reconnect: event stored while disconnected is refetched
            state["events"] = [{"id": "wt-daemon-002", "type": "freeform"}]
            connections_before = state["sse_connections"]
            state["sse_drop"] = True
            reconnected = wait_for(
                lambda: state["sse_connections"] > connections_before)
            state["sse_drop"] = False
            check("daemon: reconnects after sse drop", reconnected)
            check("daemon: reconnect refetches pending",
                  wait_for(lambda: os.path.exists(
                      os.path.join(home, "hooks/spool/bidipoqo/in/wt-daemon-002.json"))
                      and "wt-daemon-002" in state["claims"]))
            # state-file kill switch stops the running daemon
            off_file = os.path.join(state_dir, "bridge-daemon.off")
            with open(off_file, "w") as f:
                f.write("off\n")
            try:
                daemon.wait(timeout=6)
                stopped = daemon.returncode == 0
            except subprocess.TimeoutExpired:
                stopped = False
            check("daemon: off-file kill switch stops it cleanly", stopped)
            check("daemon: pidfile removed on clean exit",
                  not os.path.exists(pidfile))
            os.unlink(off_file)
        finally:
            if daemon.poll() is None:
                daemon.terminate()
                try:
                    daemon.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    daemon.kill()
        # sigterm: fresh daemon terminates clean, pidfile removed
        daemon = subprocess.Popen(
            [sys.executable, BRIDGE, "daemon"], env=daemon_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            started = wait_for(lambda: os.path.exists(pidfile))
            daemon.terminate()
            daemon.wait(timeout=6)
            check("daemon: sigterm clean exit, pidfile removed",
                  started and daemon.returncode == 0
                  and not os.path.exists(pidfile))
        finally:
            if daemon.poll() is None:
                daemon.kill()

        # 7. usage error (no subcommand) still exits 0 — never breaks a caller
        r = subprocess.run([sys.executable, BRIDGE],
                           capture_output=True, text=True, env=base_env)
        check("no subcommand: exit 0", r.returncode == 0, r.stdout + r.stderr)

        httpd.shutdown()

    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
