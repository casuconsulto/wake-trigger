#!/usr/bin/env python3
"""tests for wake-trigger harness + hook script. run: python3 tests/test-harness.py

serves a test payload from a local http server and maps
test.casuconsulto.click to 127.0.0.1 with curl --resolve, so the host
check passes and the download path is exercised for real. nothing
here weakens the host check.
"""
import base64
import functools
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "harness"))
import harness as H  # noqa: E402

PRIV = os.path.join(ROOT, "keys", "publisher-private.pem")
PUB = os.path.join(ROOT, "keys", "publisher-public.pem")
HARNESS = os.path.join(ROOT, "harness", "harness.py")
HOOK = os.path.join(ROOT, "hooks", "wake-spool.sh")
RUNTIME = os.path.expanduser("~/hooks/runtime/hatch_hook_runtime.sh")

PASS = 0
FAIL = 0


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    """payload file server for tests; request logging silenced."""
    def log_message(self, *args):
        pass


def check(name, cond, detail=""):
    """record one named assertion; main exits non-zero if any failed."""
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS: %s" % name)
    else:
        FAIL += 1
        print("FAIL: %s %s" % (name, detail))


def fmt(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now():
    return datetime.now(timezone.utc)


def sign_obj(obj):
    """sign an event dict the way the publisher does, return it with signature.

    lets tests craft events the sign cli would refuse (bad host, unknown
    type, expired) while keeping the signature valid, so each rejection
    is attributable to the one check under test.
    """
    sig = H.run_openssl_sign(PRIV, H.canonical_json(obj))
    event = dict(obj)
    event["signature"] = base64.b64encode(sig).decode("ascii")
    return event


def make_event(job_id, job_type, payload_url, manifest, ts=None, exp=None):
    """build a signed event with overridable type/url/manifest/timestamps."""
    ts = ts or now()
    exp = exp or (ts + timedelta(seconds=3600))
    obj = {
        "id": job_id,
        "type": job_type,
        "timestamp": fmt(ts),
        "expires_at": fmt(exp),
        "manifest": manifest,
        "payload_url": payload_url,
    }
    return sign_obj(obj)


def verify_event(event, state_dir, record=True):
    """run harness verify as a subprocess against a temp state dir.

    subprocess, not import: the cli exit code and stdout/stderr contract
    are part of what is being tested. record=False passes --no-record
    (replay recording off) for checks that reuse an id.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(event, f)
        path = f.name
    try:
        cmd = [sys.executable, HARNESS, "verify", "--event", path,
               "--public-key", PUB, "--state-dir", state_dir]
        if not record:
            cmd.append("--no-record")
        r = subprocess.run(cmd, capture_output=True, text=True,
                           env=os.environ.copy())
        return r
    finally:
        os.unlink(path)


def main():
    """run the suite: happy path, every rejection path, hook, worker, config.

    all state in temp dirs; the real spool/state are never touched. the
    payload is served locally and test.casuconsulto.click is mapped to
    127.0.0.1 via WAKE_CURL_RESOLVE, so the trusted-host check and the
    download path are exercised for real instead of mocked.
    """
    with tempfile.TemporaryDirectory() as tmp:
        # payload server: serve tmp/www on a free port
        www = os.path.join(tmp, "www", "payload")
        os.makedirs(www)
        with open(os.path.join(www, "freeform.json"), "w") as f:
            json.dump({"message": "hello from the wake-trigger test payload"}, f)
        with open(os.path.join(www, "deploy-wordspace.json"), "w") as f:
            json.dump({"export_path": None}, f)
        handler = functools.partial(QuietHandler,
                                    directory=os.path.join(tmp, "www"))
        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        os.environ["WAKE_CURL_RESOLVE"] = "test.casuconsulto.click:%d:127.0.0.1" % port
        payload_url = "http://test.casuconsulto.click:%d/payload/freeform.json" % port
        manifest = {"inputs": [payload_url], "outputs": ["~/hooks/spool/out/x.json"]}
        state = os.path.join(tmp, "state")

        # 1. happy path: freeform verifies, payload returned
        ev = make_event("wt-test-001", "freeform", payload_url, manifest)
        r = verify_event(ev, state, record=True)
        ok = r.returncode == 0
        payload = None
        if ok:
            try:
                payload = json.loads(r.stdout)["payload"]
            except Exception:
                ok = False
        check("freeform happy path verifies", ok, r.stderr.strip())
        check("freeform payload message returned",
              payload and payload.get("message") == "hello from the wake-trigger test payload")

        # 2a. host: casuconsulto.click.evil.com must reject before download
        ev_bad = make_event("wt-test-002", "freeform",
                            "https://casuconsulto.click.evil.com/payload/freeform.json", manifest)
        r = verify_event(ev_bad, state, record=False)
        check("reject host casuconsulto.click.evil.com",
              r.returncode != 0 and "untrusted host" in r.stderr, r.stderr.strip())

        # 2b. host: example.com must reject
        ev_bad = make_event("wt-test-003", "freeform",
                            "https://example.com/payload.json", manifest)
        r = verify_event(ev_bad, state, record=False)
        check("reject host example.com",
              r.returncode != 0 and "untrusted host" in r.stderr, r.stderr.strip())

        # 2c. host: evilcasuconsulto.click (no dot) must reject
        ev_bad = make_event("wt-test-004", "freeform",
                            "https://evilcasuconsulto.click/payload.json", manifest)
        r = verify_event(ev_bad, state, record=False)
        check("reject host evilcasuconsulto.click",
              r.returncode != 0 and "untrusted host" in r.stderr, r.stderr.strip())

        # 3. bad signature: tamper manifest after signing
        ev = make_event("wt-test-005", "freeform", payload_url, manifest)
        ev["manifest"] = {"inputs": ["https://evil.example/"], "outputs": []}
        r = verify_event(ev, state, record=False)
        check("reject tampered manifest (bad signature)",
              r.returncode != 0 and "bad signature" in r.stderr, r.stderr.strip())

        # 4. expired event
        past = now() - timedelta(seconds=7200)
        ev = make_event("wt-test-006", "freeform", payload_url, manifest,
                        ts=past, exp=past + timedelta(seconds=3600))
        r = verify_event(ev, state, record=False)
        check("reject expired event",
              r.returncode != 0 and "expired" in r.stderr, r.stderr.strip())

        # 5. replay: same id twice, second must fail
        ev = make_event("wt-test-007", "freeform", payload_url, manifest)
        r1 = verify_event(ev, state, record=True)
        r2 = verify_event(ev, state, record=True)
        check("replay: first use ok", r1.returncode == 0, r1.stderr.strip())
        check("replay: second use rejected",
              r2.returncode != 0 and "replay" in r2.stderr, r2.stderr.strip())

        # 6. unknown job type
        ev = make_event("wt-test-008", "do-anything", payload_url, manifest)
        r = verify_event(ev, state, record=False)
        check("reject unknown job type",
              r.returncode != 0 and "unknown job type" in r.stderr, r.stderr.strip())

        # 7. timestamp too far in the future
        future = now() + timedelta(days=1)
        ev = make_event("wt-test-009", "freeform", payload_url, manifest,
                        ts=future, exp=future + timedelta(seconds=3600))
        r = verify_event(ev, state, record=False)
        check("reject timestamp too far in future",
              r.returncode != 0 and "future" in r.stderr, r.stderr.strip())

        # 8. sign cli end to end: sign, then verify the file it wrote
        out_dir = os.path.join(tmp, "spool-in")
        os.makedirs(out_dir)
        manifest_path = os.path.join(tmp, "manifest.json")
        with open(manifest_path, "w") as f:
            json.dump(manifest, f)
        r = subprocess.run(
            [sys.executable, HARNESS, "sign", "--type", "freeform",
             "--manifest", manifest_path, "--payload-url", payload_url,
             "--id", "wt-test-010", "--private-key", PRIV, "--out-dir", out_dir],
            capture_output=True, text=True, env=os.environ.copy())
        check("sign cli writes event", r.returncode == 0 and os.path.exists(os.path.join(out_dir, "wt-test-010.json")), r.stderr.strip())
        if r.returncode == 0:
            r2 = subprocess.run(
                [sys.executable, HARNESS, "verify", "--event", os.path.join(out_dir, "wt-test-010.json"),
                 "--public-key", PUB, "--state-dir", state],
                capture_output=True, text=True, env=os.environ.copy())
            check("sign cli event verifies", r2.returncode == 0, r2.stderr.strip())

        # 9. hook script: dry run must not consume, live run claims + wakes
        home = os.path.join(tmp, "home")
        for d in ("hooks/spool/bidipoqo/in", "hooks/spool/bidipoqo/processing", "hooks/spool/bidipoqo/out", "hooks/spool/pair-terminal/in", "hooks/spool/pair-terminal/processing", "hooks/spool/pair-terminal/out"):
            os.makedirs(os.path.join(home, d))
        ev = make_event("wt-test-011", "freeform", payload_url, manifest)
        with open(os.path.join(home, "hooks/spool/bidipoqo/in/wt-test-011.json"), "w") as f:
            json.dump(ev, f)
        env = os.environ.copy()
        env["HOME"] = home
        env["HATCH_HOOK_RUNTIME"] = RUNTIME
        env["HATCH_HOOK_DRY_RUN"] = "1"
        # single-pass: the blocking wait would hold the empty-spool
        # live run for the full 240s block budget
        env["WAKE_POLL_BLOCK_SECONDS"] = "0"
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env)
        check("hook dry run stays silent and keeps the file",
              "HATCH_HOOK_RESULT" in r.stdout and '"decision":"silent"' in r.stdout
              and os.path.exists(os.path.join(home, "hooks/spool/bidipoqo/in/wt-test-011.json")),
              r.stdout.strip() + r.stderr.strip())
        env["HATCH_HOOK_DRY_RUN"] = "0"
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env)
        check("hook live run wakes and claims the file",
              "HATCH_HOOK_RESULT" in r.stdout and '"decision":"wake"' in r.stdout
              and os.path.exists(os.path.join(home, "hooks/spool/bidipoqo/processing/wt-test-011.json"))
              and not os.path.exists(os.path.join(home, "hooks/spool/bidipoqo/in/wt-test-011.json")),
              r.stdout.strip() + r.stderr.strip())

        # phase 2 claim isolation: pair-terminal job is invisible to
        # the default (bidipoqo) hook, claimed by the pair hook set
        ev2 = make_event("wt-test-012", "freeform", payload_url, manifest)
        with open(os.path.join(home, "hooks/spool/pair-terminal/in/wt-test-012.json"), "w") as f:
            json.dump(ev2, f)
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env)
        check("hook does not claim pair-terminal job",
              '"decision":"silent"' in r.stdout
              and os.path.exists(os.path.join(home, "hooks/spool/pair-terminal/in/wt-test-012.json")),
              r.stdout.strip() + r.stderr.strip())
        env_pair = dict(env, WAKE_HOOK_HANDLERS="pair-terminal",
                        WAKE_HOOK_OWNER="0")
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env_pair)
        check("pair hook claims pair-terminal job in its dir",
              '"decision":"wake"' in r.stdout
              and os.path.exists(os.path.join(home, "hooks/spool/pair-terminal/processing/wt-test-012.json")),
              r.stdout.strip() + r.stderr.strip())
        # no jobs left: silent
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env)
        check("hook with empty spool stays silent",
              '"decision":"silent"' in r.stdout, r.stdout.strip())

        # 9b. bridge daemon supervisor + reconciliation cadence.
        # stub bridge.py under the temp home: daemon writes its
        # pidfile and sleeps, sync drops a marker. chain-scan.py is
        # absent under the temp home, which the hook swallows.
        home2 = os.path.join(tmp, "home2")
        for d in ("hooks/spool/in", "hooks/spool/processing", "hooks/spool/out",
                  "hooks/state/wake-trigger", ".config/bidipoqo",
                  "workspace/wake-trigger/bridge",
                  "workspace/wake-trigger/hooks"):
            os.makedirs(os.path.join(home2, d))
        # reconciler + registry, invoked from the repo path like
        # chain-scan.py; registry ~ paths expand into the temp home
        import shutil
        for name in ("reconcile.py", "handlers.json"):
            shutil.copy(os.path.join(ROOT, "hooks", name),
                        os.path.join(home2, "workspace/wake-trigger/hooks", name))
        with open(os.path.join(home2, ".config/bidipoqo/bridge.json"), "w") as f:
            json.dump({"token": "test"}, f)
        stub = os.path.join(home2, "workspace/wake-trigger/bridge/bridge.py")
        with open(stub, "w") as f:
            f.write(
                "import os, sys, time\n"
                "state = os.path.expanduser('~/hooks/state/wake-trigger')\n"
                "if sys.argv[1:] == ['daemon']:\n"
                "    with open(os.path.join(state, 'bridge-daemon.pid'), 'w') as fh:\n"
                "        fh.write(str(os.getpid()) + '\\n')\n"
                "    time.sleep(60)\n"
                "elif sys.argv[1:] == ['sync']:\n"
                "    open(os.path.join(state, 'sync-marker'), 'w').close()\n"
            )
        env2 = os.environ.copy()
        env2["HOME"] = home2
        env2["HATCH_HOOK_RUNTIME"] = RUNTIME
        env2["WAKE_POLL_BLOCK_SECONDS"] = "0"
        state2 = os.path.join(home2, "hooks/state/wake-trigger")
        pidfile2 = os.path.join(state2, "bridge-daemon.pid")
        marker2 = os.path.join(state2, "sync-marker")
        # dry run: no daemon start, no sync, no state writes
        env2["HATCH_HOOK_DRY_RUN"] = "1"
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env2)
        check("hook dry run: no daemon start, no sync marker",
              '"decision":"silent"' in r.stdout
              and not os.path.exists(pidfile2)
              and not os.path.exists(marker2),
              r.stdout.strip() + r.stderr.strip())
        # live empty spool: supervisor starts the daemon; healthy +
        # no last-sync stamp yet, so reconciliation sync runs once
        env2["HATCH_HOOK_DRY_RUN"] = "0"
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env2)
        daemon_pid = None
        if os.path.exists(pidfile2):
            with open(pidfile2) as f:
                daemon_pid = int(f.read().strip())
        check("supervisor starts bridge daemon, first sync runs",
              '"decision":"silent"' in r.stdout
              and daemon_pid is not None
              and os.path.exists(marker2),
              r.stdout.strip() + r.stderr.strip())
        # healthy daemon + fresh stamp: sync skipped
        os.unlink(marker2)
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env2)
        check("healthy daemon + fresh sync: reconciliation skipped",
              '"decision":"silent"' in r.stdout
              and not os.path.exists(marker2),
              r.stdout.strip() + r.stderr.strip())
        # stale stamp: reconciliation runs again
        with open(os.path.join(state2, "bridge-last-sync"), "w") as f:
            f.write("1\n")
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env2)
        check("stale sync stamp: reconciliation runs",
              os.path.exists(marker2), r.stdout.strip() + r.stderr.strip())
        # kill switch off-file: daemon not restarted, sync every pass
        if daemon_pid is not None:
            os.kill(daemon_pid, 9)
        with open(os.path.join(state2, "bridge-daemon.off"), "w") as f:
            f.write("off\n")
        os.unlink(marker2)
        r = subprocess.run(["bash", HOOK], capture_output=True, text=True, env=env2)
        check("kill switch: no restart, sync covers the pass",
              '"decision":"silent"' in r.stdout
              and os.path.exists(marker2),
              r.stdout.strip() + r.stderr.strip())

        # 10. worker: freeform must NOT run through the script worker.
        # the script writes an error result explaining freeform jobs
        # belong to the agent worker (hooks/PROMPT.md) — safety net only.
        out_dir = os.path.join(tmp, "out")
        ev = make_event("wt-test-012", "freeform", payload_url, manifest)
        r = verify_event(ev, state, record=True)
        check("worker freeform: verify ok", r.returncode == 0, r.stderr.strip())
        if r.returncode == 0:
            verified_path = os.path.join(tmp, "verified-012.json")
            with open(verified_path, "w") as f:
                f.write(r.stdout)
            r2 = subprocess.run(
                [sys.executable, os.path.join(ROOT, "harness", "worker.py"),
                 "--verified-json", verified_path, "--out-dir", out_dir],
                capture_output=True, text=True, env=os.environ.copy())
            result_path = os.path.join(out_dir, "wt-test-012.json")
            res = None
            if os.path.exists(result_path):
                with open(result_path) as f:
                    res = json.load(f)
            check("worker freeform: error result, agent worker required",
                  r2.returncode != 0 and res is not None and res.get("status") == "error"
                  and "agent worker" in res.get("summary", "")
                  and res.get("details", {}).get("message") == "hello from the wake-trigger test payload",
                  r2.stdout.strip() + r2.stderr.strip())

        # 11. worker: deploy-wordspace dry run (validation + extraction, no live deploy)
        deploy_url = "http://test.casuconsulto.click:%d/payload/deploy-wordspace.json" % port
        deploy_manifest = {"inputs": [deploy_url,
                                      os.path.expanduser("~/workspace/etymology-explorer/build/deploy-wordspace.sh")],
                           "outputs": ["~/hooks/spool/out/wt-test-013.json"]}
        ev = make_event("wt-test-013", "deploy-wordspace", deploy_url, deploy_manifest)
        r = verify_event(ev, state, record=True)
        check("worker deploy dry run: verify ok", r.returncode == 0, r.stderr.strip())
        if r.returncode == 0:
            verified_path = os.path.join(tmp, "verified-013.json")
            with open(verified_path, "w") as f:
                f.write(r.stdout)
            r2 = subprocess.run(
                [sys.executable, os.path.join(ROOT, "harness", "worker.py"),
                 "--verified-json", verified_path, "--out-dir", out_dir, "--dry-run"],
                capture_output=True, text=True, env=os.environ.copy())
            result_path = os.path.join(out_dir, "wt-test-013.json")
            res = None
            if os.path.exists(result_path):
                with open(result_path) as f:
                    res = json.load(f)
            checks = (res or {}).get("details", {}).get("checks", {})
            check("worker deploy dry run: result ok, script exists, deploy dir complete",
                  r2.returncode == 0 and res is not None and res.get("status") == "ok"
                  and checks.get("script_exists") is True
                  and checks.get("deploy_dir_files", {}).get("index.html") is True
                  and "deploy-wordspace.sh" in res.get("summary", ""),
                  r2.stdout.strip() + r2.stderr.strip())

        # 11b. worker: deploy script/dir/site are configurable via env
        # (WAKE_DEPLOY_SCRIPT / WAKE_DEPLOY_DIR / WAKE_SITE_URL, else the
        # same config file as the trusted domain, else the defaults).
        # a dry run with override paths reports those paths, not the defaults.
        cfg_verified = {"id": "wt-test-013b", "type": "deploy-wordspace",
                        "payload": {}}
        cfg_verified_path = os.path.join(tmp, "verified-013b.json")
        with open(cfg_verified_path, "w") as f:
            json.dump(cfg_verified, f)
        cfg_env = os.environ.copy()
        cfg_env["WAKE_DEPLOY_SCRIPT"] = "/nonexistent/deploy-test.sh"
        cfg_env["WAKE_DEPLOY_DIR"] = "/nonexistent/deploy-dir"
        cfg_env["WAKE_SITE_URL"] = "https://example.test"
        r3 = subprocess.run(
            [sys.executable, os.path.join(ROOT, "harness", "worker.py"),
             "--verified-json", cfg_verified_path, "--out-dir", out_dir,
             "--dry-run"],
            capture_output=True, text=True, env=cfg_env)
        cfg_result_path = os.path.join(out_dir, "wt-test-013b.json")
        cfg_res = None
        if os.path.exists(cfg_result_path):
            with open(cfg_result_path) as f:
                cfg_res = json.load(f)
        cfg_checks = (cfg_res or {}).get("details", {}).get("checks", {})
        check("worker deploy config: env overrides script, dir, site",
              r3.returncode == 0 and cfg_res is not None
              and (cfg_res.get("details", {}).get("command") or [None])[0]
              == "/nonexistent/deploy-test.sh"
              and cfg_checks.get("script_exists") is False
              and all(v is False
                      for v in cfg_checks.get("deploy_dir_files", {}).values()),
              r3.stdout.strip() + r3.stderr.strip())

        # 12. trusted domain is configurable: env var overrides the default
        old_resolve = os.environ.get("WAKE_CURL_RESOLVE")
        old_domain = os.environ.get("WAKE_TRUSTED_DOMAIN")
        try:
            # unit: normalisation strips scheme, path, dots, case, whitespace
            check("trusted domain: normalise strips scheme/path/dots/case",
                  H.normalize_domain("HTTPS://Example.TEST./payload") == "example.test"
                  and H.normalize_domain(".casuconsulto.click") == "casuconsulto.click"
                  and H.normalize_domain("  example.com  ") == "example.com"
                  and H.normalize_domain("") == "")
            # unit: config file is used when env is unset, env beats file
            cfg_home = os.path.join(tmp, "cfg-home")
            cfg_dir = os.path.join(cfg_home, ".config", "wake-trigger")
            os.makedirs(cfg_dir)
            with open(os.path.join(cfg_dir, "config.json"), "w") as f:
                json.dump({"trusted_domain": "config.example"}, f)
            old_home = os.environ.get("HOME")
            os.environ["HOME"] = cfg_home
            os.environ.pop("WAKE_TRUSTED_DOMAIN", None)
            check("trusted domain: config file used when env unset",
                  H.trusted_domain() == "config.example")
            os.environ["WAKE_TRUSTED_DOMAIN"] = "env.example"
            check("trusted domain: env beats config file",
                  H.trusted_domain() == "env.example")
            if old_home is None:
                del os.environ["HOME"]
            else:
                os.environ["HOME"] = old_home

            # live: with WAKE_TRUSTED_DOMAIN=example.test, an
            # app.example.test payload verifies, casuconsulto.click fails
            os.environ["WAKE_TRUSTED_DOMAIN"] = "example.test"
            os.environ["WAKE_CURL_RESOLVE"] = "app.example.test:%d:127.0.0.1" % port
            custom_url = "http://app.example.test:%d/payload/freeform.json" % port
            custom_manifest = {"inputs": [custom_url], "outputs": ["~/hooks/spool/out/x.json"]}
            ev = make_event("wt-test-014", "freeform", custom_url, custom_manifest)
            r = verify_event(ev, state, record=True)
            ok = r.returncode == 0
            if ok:
                try:
                    ok = json.loads(r.stdout)["payload"].get("message") == "hello from the wake-trigger test payload"
                except Exception:
                    ok = False
            check("trusted domain: custom domain verifies", ok, r.stderr.strip())
            ev = make_event("wt-test-015", "freeform", payload_url, manifest)
            r = verify_event(ev, state, record=False)
            check("trusted domain: default domain fails under custom config",
                  r.returncode != 0 and "untrusted host" in r.stderr, r.stderr.strip())
            # lookalikes under the custom domain are still rejected
            for bad_id, bad_url in (
                ("wt-test-016", "https://evilexample.test/payload.json"),
                ("wt-test-017", "https://example.test.evil.com/payload.json"),
                ("wt-test-018", "https://badexample.test/payload.json"),
            ):
                ev = make_event(bad_id, "freeform", bad_url, custom_manifest)
                r = verify_event(ev, state, record=False)
                check("trusted domain: reject lookalike %s" % bad_url.split("/")[2],
                      r.returncode != 0 and "untrusted host" in r.stderr, r.stderr.strip())
            # default restored: casuconsulto.click verifies again
            os.environ.pop("WAKE_TRUSTED_DOMAIN", None)
            os.environ["WAKE_CURL_RESOLVE"] = old_resolve
            ev = make_event("wt-test-019", "freeform", payload_url, manifest)
            r = verify_event(ev, state, record=True)
            check("trusted domain: default restored, casuconsulto.click verifies",
                  r.returncode == 0, r.stderr.strip())
        finally:
            if old_domain is None:
                os.environ.pop("WAKE_TRUSTED_DOMAIN", None)
            else:
                os.environ["WAKE_TRUSTED_DOMAIN"] = old_domain
            if old_resolve is None:
                os.environ.pop("WAKE_CURL_RESOLVE", None)
            else:
                os.environ["WAKE_CURL_RESOLVE"] = old_resolve

        # 13. manifest inputs as a string (not a list) must be rejected.
        # the sign cli already type-checks this; verify must match, so a
        # hand-signed event with string inputs cannot slip through.
        str_manifest = {"inputs": payload_url, "outputs": ["~/hooks/spool/out/x.json"]}
        ev = make_event("wt-test-020", "freeform", payload_url, str_manifest)
        r = verify_event(ev, state, record=False)
        check("reject manifest inputs as a string",
              r.returncode == 3 and "must be lists" in r.stderr, r.stderr.strip())

        # 14. payload over the 100000-byte cap must be rejected.
        # measured on the raw downloaded body bytes; a 4588-char payload
        # (the connector's over-api-cap path) still verifies fine.
        big_path = os.path.join(www, "big.json")
        with open(big_path, "w") as f:
            json.dump({"message": "x" * 100050}, f)
        big_url = "http://test.casuconsulto.click:%d/payload/big.json" % port
        big_manifest = {"inputs": [big_url], "outputs": ["~/hooks/spool/out/x.json"]}
        ev = make_event("wt-test-021", "freeform", big_url, big_manifest)
        r = verify_event(ev, state, record=False)
        check("reject payload over 100000 bytes",
              r.returncode == 3 and "too large" in r.stderr, r.stderr.strip())

        # 15. manifest.origin: declared submitter label, signed with the
        # manifest. well-formed origin verifies and round-trips; absent
        # origin verifies exactly as before (backward compatible);
        # malformed origin is rejected at verify even hand-signed, and
        # the sign cli refuses to sign one.
        origin_manifest = dict(manifest, origin="hardchats")
        ev = make_event("wt-test-022", "freeform", payload_url, origin_manifest)
        r = verify_event(ev, state, record=False)
        got_origin = None
        if r.returncode == 0:
            try:
                got_origin = json.loads(r.stdout)["manifest"].get("origin")
            except Exception:
                pass
        check("manifest.origin verifies and round-trips",
              r.returncode == 0 and got_origin == "hardchats", r.stderr.strip())
        for bad_origin in ("", "has space", "slash/origin", "x" * 65, 42, None):
            bad_manifest = dict(manifest, origin=bad_origin)
            ev = make_event("wt-test-023", "freeform", payload_url, bad_manifest)
            r = verify_event(ev, state, record=False)
            check("reject malformed manifest.origin %r" % (bad_origin,),
                  r.returncode == 3 and "origin" in r.stderr, r.stderr.strip())
        check("valid_origin charset/length rule",
              H.valid_origin("bidipoqo-page") and H.valid_origin("a.b_c-1")
              and not H.valid_origin("") and not H.valid_origin("a b")
              and not H.valid_origin("x" * 65) and not H.valid_origin(None))
        # sign cli refuses a malformed origin (nothing written)
        bad_manifest_path = os.path.join(tmp, "bad-origin-manifest.json")
        with open(bad_manifest_path, "w") as f:
            json.dump(dict(manifest, origin="bad origin!"), f)
        r = subprocess.run(
            [sys.executable, HARNESS, "sign", "--type", "freeform",
             "--manifest", bad_manifest_path, "--payload-url", payload_url,
             "--private-key", PRIV, "--out-dir", os.path.join(tmp, "spool")],
            capture_output=True, text=True, env=os.environ.copy())
        check("sign cli refuses malformed manifest.origin",
              r.returncode == 2 and "origin" in r.stderr, r.stderr.strip())

        # 16. manifest.chain: multi-turn linkage signed with the
        # manifest. well-formed chain verifies and round-trips;
        # malformed chain is rejected at verify even hand-signed, and
        # the sign cli refuses to sign one.
        chain = {"id": "bp-20261212-010000-abc123", "turn": 2,
                 "parent_id": "bp-20261212-010000-abc123", "turn_cap": 3,
                 "started_at": "2026-12-12T01:00:00Z",
                 "deadline_at": "2026-12-12T02:00:00Z"}
        ev = make_event("wt-test-024", "freeform", payload_url,
                        dict(manifest, origin="hardchats", chain=chain))
        r = verify_event(ev, state, record=False)
        got_chain = None
        if r.returncode == 0:
            try:
                got_chain = json.loads(r.stdout)["manifest"].get("chain")
            except Exception:
                pass
        check("manifest.chain verifies and round-trips",
              r.returncode == 0 and got_chain == chain, r.stderr.strip())
        bad_chains = [
            "not-a-dict", {}, {"id": "bp-x"}, {"turn": 1},
            {"id": "bad id!", "turn": 1}, {"id": "bp-x", "turn": 0},
            {"id": "bp-x", "turn": True}, {"id": "bp-x", "turn": "2"},
            {"id": "bp-x", "turn": 1, "turn_cap": 0},
            {"id": "bp-x", "turn": 1, "parent_id": "bad id!"},
            {"id": "bp-x", "turn": 1, "deadline_at": "not-a-time"},
            {"id": "bp-x", "turn": 1, "extra": "payload smuggling"},
        ]
        for bad_chain in bad_chains:
            ev = make_event("wt-test-025", "freeform", payload_url,
                            dict(manifest, chain=bad_chain))
            r = verify_event(ev, state, record=False)
            check("reject malformed manifest.chain %r" % (bad_chain,),
                  r.returncode == 3 and "chain" in r.stderr, r.stderr.strip())
        check("valid_chain minimal + turn-1 shapes",
              H.valid_chain({"id": "bp-x", "turn": 1})
              and H.valid_chain({"id": "bp-x", "turn": 1, "parent_id": None})
              and not H.valid_chain(None))
        bad_chain_path = os.path.join(tmp, "bad-chain-manifest.json")
        with open(bad_chain_path, "w") as f:
            json.dump(dict(manifest, chain={"id": "bp-x", "turn": 0}), f)
        r = subprocess.run(
            [sys.executable, HARNESS, "sign", "--type", "freeform",
             "--manifest", bad_chain_path, "--payload-url", payload_url,
             "--private-key", PRIV, "--out-dir", os.path.join(tmp, "spool")],
            capture_output=True, text=True, env=os.environ.copy())
        check("sign cli refuses malformed manifest.chain",
              r.returncode == 2 and "chain" in r.stderr, r.stderr.strip())

        httpd.shutdown()

    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
