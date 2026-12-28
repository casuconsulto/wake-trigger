#!/usr/bin/env python3
"""wake-trigger worker — run a verified job and write the result.

takes the verified json printed by `harness.py verify` (stdin or a
file), does the work for the job type, and writes the result atomically
to ~/hooks/spool/<handler>/out/<id>.json.

freeform jobs are the exception: the payload is an arbitrary
instruction for the agent worker, so this script cannot run them — it
writes an error result explaining that instead. see hooks/PROMPT.md.

this is the part the hook worker runs after harness verification. it
is a plain script so the job path is testable without an agent turn.

usage:
  harness.py verify --event ... | python3 harness/worker.py
  python3 harness/worker.py --verified-json verified.json --dry-run
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

CONFIG_FILE = "~/.config/wake-trigger/config.json"


def config_value(env_name, file_key, default):
    """priority: env var, then the config file, then default.

    same shape as harness.trusted_domain(): the config file is
    ~/.config/wake-trigger/config.json, e.g.
    {"deploy_script": "~/wordspace/deploy.sh"}. a bad or missing config
    file just falls through to the default.
    """
    env_val = os.environ.get(env_name, "")
    if env_val:
        return env_val
    try:
        path = os.path.expanduser(CONFIG_FILE)
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict):
                file_val = cfg.get(file_key, "")
                if file_val:
                    return file_val
    except Exception:
        pass
    return default


DEPLOY_SCRIPT = os.path.expanduser(config_value(
    "WAKE_DEPLOY_SCRIPT", "deploy_script",
    "~/workspace/etymology-explorer/build/deploy-wordspace.sh"))
DEPLOY_DIR = os.path.expanduser(config_value(
    "WAKE_DEPLOY_DIR", "deploy_dir",
    "~/workspace/vercel-apps/wordspace"))
SITE = config_value(
    "WAKE_SITE_URL", "site_url",
    "https://wordspace.casuconsulto.click")
DEPLOY_FILES = ["index.html", "apple-touch-icon.png", "og-image.png",
                "icon-192.png", "icon-512.png", "manifest.webmanifest", "sw.js"]


def now_utc():
    return datetime.now(timezone.utc)


def fmt_time(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path, obj):
    """write json via temp file in the same dir, then rename into place.

    the result file is what a waiting publisher/bridge polls for; it must
    never be observable half-written.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")
    os.rename(tmp, path)


def result(job_id, job_type, started, status, summary, details, extra_outputs):
    """build the official result object written to spool/out/<id>.json.

    shape is fixed by SPEC.md: {id, type, status, started_at,
    finished_at, summary, details, extra_outputs}. status is ok|error;
    on error, summary is the error message and details carries the
    reason. extra_outputs lists files written beyond the official result.
    """
    return {
        "id": job_id,
        "type": job_type,
        "status": status,
        "started_at": fmt_time(started),
        "finished_at": fmt_time(now_utc()),
        "summary": summary,
        "details": details,
        "extra_outputs": extra_outputs,
    }


def run_freeform(verified, dry_run):
    """safety net only. a freeform payload is an arbitrary instruction
    for the agent worker — this script cannot act on it, so it must
    never run a freeform job. the agent worker (hooks/PROMPT.md) does
    the work; this branch just explains that in the result file."""
    payload = verified.get("payload") or {}
    message = payload.get("message", "")
    summary = ("freeform jobs must be run by the agent worker, not the "
               "script worker — see hooks/PROMPT.md")
    details = {"message": message,
               "reason": "freeform payload is an arbitrary instruction, "
                         "not text to echo; only the agent worker can act on it"}
    return "error", summary, details


def deploy_command(payload):
    """deploy argv for a deploy-wordspace payload.

    payload export_path, when given, is passed to the deploy script;
    without one the script reuses the current deploy copy. the artifact
    export itself is an agent step (no cli), so this script never
    produces a fresh export on its own.
    """
    export_path = (payload or {}).get("export_path")
    if export_path:
        return [DEPLOY_SCRIPT, os.path.expanduser(export_path)]
    return [DEPLOY_SCRIPT]


def run_deploy_wordspace(verified, dry_run):
    """run the configured deploy script; return (status, summary, details).

    dry_run only checks that the script exists/is executable and the
    deploy dir has the expected files -- it deploys nothing, which is
    what makes it safe for the agent worker to probe with. a real run
    trusts the deploy script's own live verification (it curl-checks the
    site) and reports the output tail, capped so results stay small.
    """
    payload = verified.get("payload") or {}
    cmd = deploy_command(payload)
    if dry_run:
        checks = {
            "script_exists": os.path.exists(DEPLOY_SCRIPT),
            "script_executable": os.access(DEPLOY_SCRIPT, os.X_OK),
            "deploy_dir_files": {f: os.path.exists(os.path.join(DEPLOY_DIR, f))
                                 for f in DEPLOY_FILES},
        }
        details = {"command": cmd, "dry_run": True, "checks": checks}
        summary = "dry run: would run %s" % " ".join(cmd)
        return "ok", summary, details
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    tail = (r.stdout + r.stderr)[-4000:]
    details = {"command": cmd, "returncode": r.returncode, "output_tail": tail}
    if r.returncode != 0:
        return "error", "deploy-wordspace failed (exit %d)" % r.returncode, details
    return "ok", "deploy-wordspace done, live verification passed: %s" % SITE, details


def main():
    """cli entry point: verified json in (stdin or --verified-json), result out.

    input must be harness verify output, not a raw event: this script
    does no verification of its own and must never be fed unverified
    input. freeform jobs get an error result here by design (agent
    worker only, see run_freeform); deploy-wordspace runs the deploy.
    unknown types and worker exceptions still produce an error result
    file -- a job must never vanish without a result. prints
    {"id", "status", "path"}; exit 0 iff status is ok.
    """
    parser = argparse.ArgumentParser(description="wake-trigger worker: run a verified job")
    parser.add_argument("--verified-json", default="-",
                        help="path to harness verify output, or - for stdin")
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--dry-run", action="store_true",
                        help="do not run the deploy script, report what would run")
    args = parser.parse_args()
    out_dir = os.path.expanduser(args.out_dir) if args.out_dir else os.path.expanduser("~/hooks/spool/bidipoqo/out")

    if args.verified_json == "-":
        raw = sys.stdin.read()
    else:
        with open(args.verified_json, "r", encoding="utf-8") as f:
            raw = f.read()
    try:
        verified = json.loads(raw)
    except Exception as exc:
        print("error: verified json is not valid json: %s" % exc, file=sys.stderr)
        return 2
    job_id = verified.get("id")
    job_type = verified.get("type")
    if not job_id or not job_type:
        print("error: verified json missing id or type", file=sys.stderr)
        return 2

    started = now_utc()
    out_path = os.path.join(out_dir, job_id + ".json")
    try:
        if job_type == "freeform":
            status, summary, details = run_freeform(verified, args.dry_run)
            extra = []
        elif job_type == "deploy-wordspace":
            status, summary, details = run_deploy_wordspace(verified, args.dry_run)
            extra = []
        else:
            status, summary, details = "error", "unknown job type: %r" % job_type, {}
            extra = []
    except Exception as exc:
        status, summary, details = "error", "worker failed: %s" % exc, {}
        extra = []
    res = result(job_id, job_type, started, status, summary, details, extra)
    atomic_write_json(out_path, res)
    print(json.dumps({"id": job_id, "status": status, "path": out_path}, sort_keys=True))
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
