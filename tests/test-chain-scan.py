#!/usr/bin/env python3
"""tests for hooks/chain-scan.py (chaining needs/failed wake detection).

run: python3 tests/test-chain-scan.py

imports chain-scan with spool/state pointed at temp dirs. covers the
wake payload, once-per-chain+turn dedupe, dry-run, unsigned-result
refusal, stale-needs guard, already-continued suppression, and
cap/deadline chain_failed. the real spool/state are not touched.
"""
import importlib.util
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "chain_scan", os.path.join(ROOT, "hooks", "chain-scan.py"))
CS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CS)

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


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class Sandbox:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="chain-scan-test-")
        for handler in ("bidipoqo", "pair-terminal"):
            for name in ("in", "out", "processing", "rejected"):
                os.makedirs(os.path.join(self.dir, "spool", handler, name))
        CS.SPOOL = os.path.join(self.dir, "spool")
        CS.STATE = os.path.join(self.dir, "state", "chain-needs-notified")

    def write(self, spool, job_id, obj):
        with open(os.path.join(self.dir, "spool", "bidipoqo", spool, job_id + ".json"),
                  "w", encoding="utf-8") as f:
            json.dump(obj, f)


def seed(sb, chain_id="bp-20261212-000000-aaaaaa", turn=1, cap=10,
         deadline=None, finished=None, with_event=True, done=False):
    now = datetime.now(timezone.utc)
    meta = {"id": chain_id, "turn": turn,
            "parent_id": None if turn == 1 else chain_id,
            "turn_cap": cap, "started_at": iso(now),
            "deadline_at": deadline or iso(now + timedelta(hours=1))}
    job_id = chain_id if turn == 1 else "bp-20261212-000009-abc123"
    if with_event:
        sb.write("processing", job_id, {
            "id": job_id, "type": "freeform",
            "manifest": {"origin": "hardchats", "chain": meta}})
    details = {"done": done, "origin": "hardchats", "chain": meta,
               "request": "original ask",
               "needs": {"deliver": {"chat": "bidipoqo", "message": "hi"}},
               "proof": "visible"}
    if done:
        details = {"done": True, "answer": "a", "origin": "hardchats",
                   "chain": meta, "request": "original ask"}
    sb.write("out", job_id, {
        "id": job_id, "status": "ok", "summary": "s",
        "finished_at": finished or iso(now), "details": details})
    return job_id


def main():
    # happy path + dedupe + payload shape
    sb = Sandbox()
    seed(sb)
    payload = CS.scan()
    check("needs wake payload",
          payload and payload["kind"] == "chain_needs"
          and payload["origin"] == "hardchats"
          and payload["request"] == "original ask"
          and payload["needs"]["deliver"]["message"] == "hi")
    CS.mark_notified(payload["_key"])
    check("dedupe once per chain+turn", CS.scan() is None)
    # dry-run path: scan does not mark by itself (main() owns marking)
    sb = Sandbox()
    seed(sb)
    check("scan repeatable before marking",
          CS.scan() is not None and CS.scan() is not None)
    check("no state file from scan alone", not os.path.exists(CS.STATE))
    # unsigned result alone cannot wake
    sb = Sandbox()
    seed(sb, with_event=False)
    check("unsigned result no wake", CS.scan() is None)
    # signed event turn mismatch no wake
    sb = Sandbox()
    job_id = seed(sb)
    sb.write("processing", job_id, {
        "id": job_id, "type": "freeform",
        "manifest": {"origin": "hardchats",
                     "chain": {"id": job_id, "turn": 7, "turn_cap": 10}}})
    check("signed mismatch no wake", CS.scan() is None)
    # stale needs (>2h, deadline still future) never wakes
    sb = Sandbox()
    old = iso(datetime.now(timezone.utc) - timedelta(hours=3))
    seed(sb, finished=old)
    check("stale needs no wake", CS.scan() is None)
    # already continued: suppressed and recorded
    sb = Sandbox()
    cid = "bp-20261212-000000-aaaaaa"
    seed(sb)
    sb.write("in", "bp-20261212-000010-def456", {
        "id": "bp-20261212-000010-def456", "type": "freeform",
        "manifest": {"origin": "hardchats",
                     "chain": {"id": cid, "turn": 2, "parent_id": cid,
                               "turn_cap": 10}}})
    check("already continued no wake", CS.scan() is None)
    check("already continued recorded",
          os.path.exists(CS.STATE)
          and "chain_needs" in open(CS.STATE).read())
    # cap reached -> chain_failed naming the stall, once
    sb = Sandbox()
    seed(sb, cap=1)
    payload = CS.scan()
    check("cap chain_failed",
          payload and payload["kind"] == "chain_failed"
          and "cap 1" in payload["error"])
    CS.mark_notified(payload["_key"])
    check("cap failed deduped", CS.scan() is None)
    # deadline passed -> chain_failed
    sb = Sandbox()
    past = iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    seed(sb, deadline=past)
    payload = CS.scan()
    check("deadline chain_failed",
          payload and payload["kind"] == "chain_failed"
          and "deadline" in payload["error"])
    # done result never wakes
    sb = Sandbox()
    seed(sb, done=True)
    check("done no wake", CS.scan() is None)
    # legacy turn 1: event without manifest.chain, id is the chain id
    sb = Sandbox()
    cid = "bp-20261212-000000-aaaaaa"
    sb.write("processing", cid, {"id": cid, "type": "freeform",
                                 "manifest": {"origin": "hardchats"}})
    sb.write("out", cid, {
        "id": cid, "status": "ok", "summary": "s",
        "finished_at": iso(datetime.now(timezone.utc)),
        "details": {"done": False, "origin": "hardchats",
                    "request": "old ask", "needs": {"x": 1},
                    "proof": "p"}})
    payload = CS.scan()
    check("legacy turn1 needs wakes",
          payload and payload["kind"] == "chain_needs"
          and payload["chain_id"] == cid and payload["turn"] == 1)
    # empty spool silent
    sb = Sandbox()
    check("empty spool silent", CS.scan() is None)

    # phase 2 ownership: pair-terminal needs invisible to bidipoqo
    # handler set, visible to pair handler set
    sb = Sandbox()
    now = datetime.now(timezone.utc)
    cid = "bp-20261212-000000-bbbbbb"
    meta = {"id": cid, "turn": 1, "parent_id": None, "turn_cap": 10,
            "started_at": iso(now),
            "deadline_at": iso(now + timedelta(hours=1))}
    for spool, obj in (
            ("processing", {"id": cid, "type": "freeform", "manifest": {
                "origin": "pair-terminal", "chain": meta}}),
            ("out", {"id": cid, "status": "ok", "summary": "s",
                     "finished_at": iso(now),
                     "details": {"done": False, "origin": "pair-terminal",
                                 "chain": meta, "request": "r",
                                 "needs": {"x": 1}, "proof": "p"}})):
        with open(os.path.join(sb.dir, "spool", "pair-terminal", spool,
                               cid + ".json"), "w") as f:
            json.dump(obj, f)
    CS.HANDLER_IDS = ["bidipoqo", "bownser-mention"]
    check("ownership: pair needs not scanned by bidipoqo hook",
          CS.scan() is None)
    CS.HANDLER_IDS = ["pair-terminal"]
    payload = CS.scan()
    check("ownership: pair needs scanned by pair hook",
          payload and payload["chain_id"] == cid)
    CS.HANDLER_IDS = []

    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
