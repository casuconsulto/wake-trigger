#!/usr/bin/env python3
"""chain-scan — detect chain needs/failed states for the hook poll.

chaining wake (dec 11, 2026): when a worker turn lands in needs, the
main agent must be woken with the needs block + chain context.
completion handoffs proved unreliable (duplicates, dec 9), so this
polls authoritative spool state instead: spool/out results with
details.done false + needs, verified against the signed processing
event (an unsigned result file alone cannot mint a wake under a
chain's origin), deduped once per chain+turn in a state file. the
main agent still re-reads chain state (connector chain-status)
before acting, so a duplicate wake cannot repeat side effects.

cap/deadline expiry surfaces the same way as kind chain_failed, once.
stale needs (past deadline, or finished over 2h ago with no deadline
on file) never wake: the spool keeps old results forever and a fresh
dedupe file must not replay history.

usage: chain-scan.py [--dry-run]
prints one json wake payload on stdout, or nothing. exit 0 always:
this runs inside the hook poll and must never break it.
env (tests): CHAIN_SCAN_SPOOL (spool root), CHAIN_SCAN_STATE (file).
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spool_layout  # noqa: E402

# phase 2 partition b: scan only this hook's handlers' dirs
# (WAKE_HOOK_HANDLERS, comma list; unset = all), dedupe state per
# handler set so two hooks never share a notified file.
SPOOL = os.environ.get("CHAIN_SCAN_SPOOL") or spool_layout.spool_root()
HANDLER_IDS = [h.strip() for h in
               os.environ.get("WAKE_HOOK_HANDLERS", "").split(",") if h.strip()]
STATE = os.environ.get("CHAIN_SCAN_STATE") or os.path.expanduser(
    "~/hooks/state/wake-trigger/chain-needs-notified"
    + ("-" + "-".join(HANDLER_IDS) if HANDLER_IDS else ""))


def _dirs(kind):
    os.environ["WAKE_SPOOL_ROOT"] = SPOOL
    return spool_layout.kind_dirs(kind, handler_ids=HANDLER_IDS or None,
                                  include_legacy=not HANDLER_IDS)
STALE_AFTER = timedelta(hours=2)


def read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def parse_iso(stamp):
    try:
        text = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        return datetime.fromisoformat(text)
    except Exception:
        return None


def load_notified():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def mark_notified(key):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "a", encoding="utf-8") as f:
        f.write(key + "\n")


def signed_event_matches(job_id, chain_id, turn):
    """true iff the claimed event on file is this chain turn.

    manifest.chain is signature-covered; matching it ties the needs
    result to a real signed turn. legacy turn 1 has no manifest.chain:
    its event id is the chain id.
    """
    for directory in _dirs("processing") + _dirs("rejected"):
        event = read_json(os.path.join(directory, job_id + ".json"))
        if not isinstance(event, dict):
            continue
        manifest = event.get("manifest") or {}
        chain = manifest.get("chain")
        if isinstance(chain, dict):
            return chain.get("id") == chain_id and chain.get("turn") == turn
        return job_id == chain_id and turn == 1
    return False


def continuation_exists(chain_id, turn):
    """true iff a later turn already exists (main agent already acted)."""
    for directory in _dirs("in") + _dirs("processing") + _dirs("rejected"):
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if not name.endswith(".json"):
                continue
            event = read_json(os.path.join(directory, name))
            chain = ((event or {}).get("manifest") or {}).get("chain")
            if (isinstance(chain, dict) and chain.get("id") == chain_id
                    and isinstance(chain.get("turn"), int)
                    and chain["turn"] > turn):
                return True
    for directory in _dirs("out"):
        try:
            names = os.listdir(directory)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".json"):
                continue
            result = read_json(os.path.join(directory, name))
            chain = ((result or {}).get("details") or {}).get("chain")
            if (isinstance(chain, dict) and chain.get("id") == chain_id
                    and isinstance(chain.get("turn"), int)
                    and chain["turn"] > turn):
                return True
    return False


def scan(now=None):
    """oldest un-notified needs/failed payload, or None."""
    now = now or datetime.now(timezone.utc)
    notified = load_notified()
    files = []
    for out_dir in _dirs("out"):
        try:
            files += [(out_dir, n) for n in os.listdir(out_dir)]
        except OSError:
            continue
    files.sort(key=lambda dn: os.path.getmtime(os.path.join(*dn))
               if os.path.exists(os.path.join(*dn)) else 0)
    seen = set()
    for out_dir, name in files:
        if name in seen:
            continue
        seen.add(name)
        if not name.endswith(".json") or ".tmp." in name:
            continue
        result = read_json(os.path.join(out_dir, name))
        if not isinstance(result, dict) or result.get("status") != "ok":
            continue
        details = result.get("details") or {}
        if details.get("done") is not False or not details.get("needs"):
            continue
        job_id = result.get("id") or name[:-5]
        chain = details.get("chain") if isinstance(details.get("chain"), dict) else {}
        chain_id = chain.get("id") or job_id
        turn = chain.get("turn") or 1
        if not signed_event_matches(job_id, chain_id, turn):
            continue
        deadline = parse_iso(chain["deadline_at"]) if chain.get("deadline_at") else None
        finished = parse_iso(result.get("finished_at") or "")
        cap = chain.get("turn_cap")
        failed = None
        if cap and turn >= cap:
            failed = ("chain turn cap %d reached at turn %d; stalled on needs"
                      % (cap, turn))
        elif deadline and now > deadline:
            failed = ("chain deadline exceeded at turn %d; stalled on needs"
                      % turn)
        kind = "chain_failed" if failed else "chain_needs"
        key = "%s:%d:%s" % (chain_id, turn, kind)
        if key in notified:
            continue
        if not failed and finished and now - finished > STALE_AFTER:
            continue
        if failed and finished and now - finished > STALE_AFTER and not deadline:
            continue
        if not failed and continuation_exists(chain_id, turn):
            # main agent already continued; record and move on
            mark_notified(key)
            continue
        return {"kind": kind, "chain_id": chain_id, "turn": turn,
                "job_id": job_id,
                "origin": details.get("origin") or "unknown",
                "request": details.get("request"),
                "needs": details.get("needs"),
                "proof": details.get("proof"),
                "error": failed, "_key": key}
    return None


def main():
    dry_run = "--dry-run" in sys.argv[1:]
    try:
        payload = scan()
    except Exception:
        return 0
    if payload is None:
        return 0
    key = payload.pop("_key")
    if not dry_run:
        try:
            mark_notified(key)
        except OSError:
            return 0
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
