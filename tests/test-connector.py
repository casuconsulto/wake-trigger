#!/usr/bin/env python3
"""tests for connector chaining (connector/bin/bidipoqo.py).

run: python3 tests/test-connector.py

imports the connector module with spool/payload/config paths pointed
at temp dirs and the payload server stubbed out. signing goes through
the real harness cli (repo key, temp spool/in), so manifest.chain is
exercised end to end. the real ~/hooks/spool/ is not touched.
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_file_location(
    "bidipoqo_connector", os.path.join(ROOT, "connector", "bin", "bidipoqo.py"))
B = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(B)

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


def quiet(fn, *args, **kwargs):
    """run fn capturing stdout; return (rc, parsed-json-or-None)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        rc = fn(*args, **kwargs)
    text = buf.getvalue().strip()
    try:
        return rc, json.loads(text) if text else None
    except ValueError:
        return rc, None


class Sandbox:
    """temp spool/payload/config wired into the connector module."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="connector-test-")
        for handler in ("bidipoqo", "bownser-mention", "pair-terminal"):
            for name in ("in", "out", "processing", "rejected"):
                os.makedirs(os.path.join(self.dir, "spool", handler, name))
        os.makedirs(os.path.join(self.dir, "payloads", "context"))
        B.SPOOL_ROOT = os.path.join(self.dir, "spool")
        B.PAYLOAD_DIR = os.path.join(self.dir, "payloads")
        B.CONTEXT_DIR = os.path.join(self.dir, "payloads", "context")
        B.CONFIG_PATH = os.path.join(self.dir, "config.json")
        B.ensure_server = lambda: True
        B.prune_payloads = lambda: None
        for var in ("WAKE_CHAIN_TURN_CAP", "WAKE_CHAIN_DEADLINE_SECONDS"):
            os.environ.pop(var, None)

    def write(self, spool, job_id, obj):
        path = os.path.join(self.dir, "spool", "bidipoqo", spool, job_id + ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        return path

    def read(self, spool, job_id):
        with open(os.path.join(self.dir, "spool", "bidipoqo", spool, job_id + ".json"),
                  encoding="utf-8") as f:
            return json.load(f)


def chain_meta(chain_id, turn=1, parent=None, cap=10, deadline=None):
    now = datetime.now(timezone.utc)
    return {"id": chain_id, "turn": turn, "parent_id": parent,
            "turn_cap": cap, "started_at": iso(now),
            "deadline_at": deadline or iso(now + timedelta(hours=1))}


def seed_needs(sb, chain_id="bp-20261212-000000-aaaaaa", cap=10,
               origin="hardchats", deadline=None, with_event=True):
    """turn-1 signed event in processing + needs result in out."""
    meta = chain_meta(chain_id, cap=cap, deadline=deadline)
    if with_event:
        sb.write("processing", chain_id, {
            "id": chain_id, "type": "freeform",
            "manifest": {"inputs": [], "outputs": [], "origin": origin,
                         "chain": meta}})
    sb.write("out", chain_id, {
        "id": chain_id, "status": "ok", "summary": "needs main agent",
        "finished_at": iso(datetime.now(timezone.utc)),
        "details": {"done": False, "origin": origin, "chain": meta,
                    "request": "original ask",
                    "needs": {"deliver": {"chat": "bidipoqo",
                                          "message": "hi"}},
                    "proof": "message visible in chat"}})
    return meta


def test_policy():
    sb = Sandbox()
    check("policy defaults", B.chain_policy("connector") ==
          {"turn_cap": 10, "deadline_seconds": 3600})
    check("policy tighten ok",
          B.chain_policy("connector", turn_cap=3)["turn_cap"] == 3)
    check("policy loosen refused",
          B.chain_policy("connector", turn_cap=11) is None)
    check("policy deadline loosen refused",
          B.chain_policy("connector", deadline_seconds=3601) is None)
    check("policy zero refused", B.chain_policy("connector", turn_cap=0) is None)
    os.environ["WAKE_CHAIN_TURN_CAP"] = "4"
    check("policy env narrows", B.chain_policy("connector")["turn_cap"] == 4)
    check("policy env ceiling binds flags",
          B.chain_policy("connector", turn_cap=5) is None)
    os.environ.pop("WAKE_CHAIN_TURN_CAP")
    with open(B.CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"chain_policy": {"default": {"turn_cap": 6},
                                    "origins": {"hardchats": {"turn_cap": 3}}}},
                   f)
    check("policy config default", B.chain_policy("connector")["turn_cap"] == 6)
    check("policy config per-origin",
          B.chain_policy("hardchats")["turn_cap"] == 3)
    with open(B.CONFIG_PATH, "w", encoding="utf-8") as f:
        f.write("not json")
    check("policy malformed config falls back",
          B.chain_policy("connector")["turn_cap"] == 10)


def test_submit_chain():
    sb = Sandbox()
    rc, out = quiet(B.cmd_submit, "say hello", 3600, [], origin="origin-probe")
    check("submit rc0", rc == 0, str(out))
    event = sb.read("in", out["id"])
    chain = event["manifest"]["chain"]
    check("submit turn1 chain in signed manifest",
          chain["id"] == out["id"] and chain["turn"] == 1
          and chain["parent_id"] is None and chain["turn_cap"] == 10)
    check("submit origin in manifest",
          event["manifest"]["origin"] == "origin-probe")
    rc, _ = quiet(B.cmd_submit, "x", 3600, [], turn_cap=11)
    check("submit loosen cap refused rc2", rc == 2)
    rc, out = quiet(B.cmd_submit, "x", 3600, [], turn_cap=2,
                    deadline_seconds=60)
    check("submit tightened policy stamped",
          rc == 0 and out["chain"]["turn_cap"] == 2)


def test_aggregate():
    sb = Sandbox()
    seed_needs(sb)
    agg = B.aggregate_local_chain(B.scan_chain("bp-20261212-000000-aaaaaa"))
    check("aggregate waiting-on-needs",
          agg["chain_state"] == "waiting-on-needs"
          and agg["needs"]["deliver"]["message"] == "hi"
          and agg["origin"] == "hardchats")
    # earliest done wins even if a later turn also finished
    sb2 = Sandbox()
    cid = "bp-20261212-000001-bbbbbb"
    for turn, answer in ((1, "first"), (2, "second")):
        jid = cid if turn == 1 else "bp-20261212-000002-cccccc"
        meta = chain_meta(cid, turn=turn, parent=None if turn == 1 else cid)
        sb2.write("out", jid, {"id": jid, "status": "ok", "summary": answer,
                               "details": {"done": True, "answer": answer,
                                           "origin": "connector",
                                           "chain": meta}})
    agg = B.aggregate_local_chain(B.scan_chain(cid))
    check("aggregate earliest done wins",
          agg["chain_state"] == "done" and agg["answer"] == "first")
    # cap reached on needs -> failed naming the stall
    sb3 = Sandbox()
    seed_needs(sb3, cap=1)
    agg = B.aggregate_local_chain(B.scan_chain("bp-20261212-000000-aaaaaa"))
    check("aggregate cap failed names stall",
          agg["chain_state"] == "failed" and "cap 1" in agg["error"])
    # deadline passed on needs -> failed
    sb4 = Sandbox()
    past = iso(datetime.now(timezone.utc) - timedelta(minutes=5))
    seed_needs(sb4, deadline=past)
    agg = B.aggregate_local_chain(B.scan_chain("bp-20261212-000000-aaaaaa"))
    check("aggregate deadline failed names stall",
          agg["chain_state"] == "failed" and "deadline" in agg["error"])
    # claimed turn, no result -> working; past deadline -> failed
    sb5 = Sandbox()
    cid = "bp-20261212-000003-dddddd"
    meta = chain_meta(cid)
    sb5.write("processing", cid, {"id": cid, "type": "freeform",
                                  "manifest": {"origin": "connector",
                                               "chain": meta}})
    agg = B.aggregate_local_chain(B.scan_chain(cid))
    check("aggregate working", agg["chain_state"] == "working")
    # legacy job, no chain metadata anywhere -> turn 1 of itself
    sb6 = Sandbox()
    cid = "bp-20261212-000004-eeeeee"
    sb6.write("out", cid, {"id": cid, "status": "ok", "summary": "old",
                           "details": {"done": False,
                                       "needs": {"x": 1}, "proof": "p"}})
    agg = B.aggregate_local_chain(B.scan_chain(cid))
    check("aggregate legacy needs turn1",
          agg["chain_state"] == "waiting-on-needs" and agg["turn"] == 1)
    # error result -> failed
    sb7 = Sandbox()
    cid = "bp-20261212-000005-ffffff"
    meta = chain_meta(cid)
    sb7.write("out", cid, {"id": cid, "status": "error",
                           "summary": "safety_check_failed",
                           "details": {"origin": "hardchats", "chain": meta}})
    agg = B.aggregate_local_chain(B.scan_chain(cid))
    check("aggregate error turn failed",
          agg["chain_state"] == "failed"
          and agg["error"] == "safety_check_failed")


def test_continue():
    sb = Sandbox()
    cid = "bp-20261212-000000-aaaaaa"
    seed_needs(sb, cap=3)
    rc, out = quiet(B.cmd_continue, cid, "delivered; proof: seq 1")
    check("continue rc0", rc == 0, str(out))
    event = sb.read("in", out["id"])
    chain = event["manifest"]["chain"]
    check("continue linkage mechanical",
          chain["id"] == cid and chain["turn"] == 2
          and chain["parent_id"] == cid)
    check("continue inherits origin+cap",
          event["manifest"]["origin"] == "hardchats"
          and chain["turn_cap"] == 3)
    inputs = event["manifest"]["inputs"]
    check("continue context files declared",
          any("previous" in u for u in inputs)
          and any("new-info" in u for u in inputs))
    prev = os.path.join(B.CONTEXT_DIR, "%s-turn2-previous.json" % cid)
    info = os.path.join(B.CONTEXT_DIR, "%s-turn2-new-info.json" % cid)
    check("continue context files written",
          os.path.exists(prev) and os.path.exists(info))
    with open(info, encoding="utf-8") as f:
        check("new-info carries report+needs",
              "delivered" in json.load(f)["main_agent_report"])
    # single-flight: second continue refused (turn 2 now exists, and
    # aggregate no longer reads waiting-on-needs on latest turn)
    rc, _ = quiet(B.cmd_continue, cid, "again")
    check("continue single-flight refused", rc == 1)
    # unknown chain
    rc, _ = quiet(B.cmd_continue, "bp-20261212-999999-abc123", "x")
    check("continue unknown chain refused", rc == 1)
    # bad id / empty text
    check("continue bad id rc2", quiet(B.cmd_continue, "nope", "x")[0] == 2)
    check("continue empty text rc2", quiet(B.cmd_continue, cid, "  ")[0] == 2)
    # unsigned result alone cannot mint a continuation
    sb2 = Sandbox()
    seed_needs(sb2, with_event=False)
    rc, _ = quiet(B.cmd_continue, cid, "delivered")
    check("continue unsigned result refused", rc == 1)
    # signed event chain mismatch refused
    sb3 = Sandbox()
    seed_needs(sb3)
    event = sb3.read("processing", cid)
    event["manifest"]["chain"]["turn"] = 7
    sb3.write("processing", cid, event)
    rc, _ = quiet(B.cmd_continue, cid, "delivered")
    check("continue signed mismatch refused", rc == 1)
    # done chain cannot continue
    sb4 = Sandbox()
    meta = chain_meta(cid)
    sb4.write("processing", cid, {"id": cid, "type": "freeform",
                                  "manifest": {"origin": "connector",
                                               "chain": meta}})
    sb4.write("out", cid, {"id": cid, "status": "ok", "summary": "done",
                           "details": {"done": True, "answer": "a",
                                       "origin": "connector",
                                       "chain": meta}})
    rc, _ = quiet(B.cmd_continue, cid, "more")
    check("continue done chain refused", rc == 1)


def test_status_and_wait():
    sb = Sandbox()
    cid = "bp-20261212-000000-aaaaaa"
    seed_needs(sb)
    rc, out = quiet(B.cmd_chain_status, cid)
    check("chain-status waiting",
          rc == 0 and out["chain_state"] == "waiting-on-needs")
    rc, out = quiet(B.cmd_chain_status, "bp-20261212-999999-abc123")
    check("chain-status unknown rc1",
          rc == 1 and out["chain_state"] == "unknown")
    check("chain-status bad id rc2", quiet(B.cmd_chain_status, "x")[0] == 2)
    # wait --chain on a done chain returns immediately
    meta = chain_meta(cid)
    sb.write("out", cid, {"id": cid, "status": "ok", "summary": "done",
                          "details": {"done": True, "answer": "final",
                                      "origin": "hardchats", "chain": meta}})
    rc, out = quiet(B.cmd_wait_chain, cid, 30)
    check("wait --chain done", rc == 0 and out["answer"] == "final")


def test_routing():
    """phase 2 partition b: origin routes submit; lookup spans dirs."""
    sb = Sandbox()
    rc, out = quiet(B.cmd_submit, "pair probe", 3600, [],
                    origin="pair-terminal")
    pair_in = os.path.join(sb.dir, "spool", "pair-terminal", "in",
                           out["id"] + ".json")
    check("routing: pair-terminal origin lands pair dir",
          rc == 0 and os.path.exists(pair_in))
    check("routing: result_state finds queued in pair dir",
          B.result_state(out["id"])[0] == "queued")
    rc, out2 = quiet(B.cmd_submit, "default probe", 3600, [],
                     origin="some-unknown-origin")
    check("routing: unknown origin lands default dir",
          rc == 0 and os.path.exists(os.path.join(
              sb.dir, "spool", "bidipoqo", "in", out2["id"] + ".json")))
    # result lookup across handler dirs
    with open(os.path.join(sb.dir, "spool", "pair-terminal", "out",
                           out["id"] + ".json"), "w") as f:
        json.dump({"id": out["id"], "status": "ok", "summary": "s",
                   "details": {"done": True, "answer": "a"}}, f)
    state, result = B.result_state(out["id"])
    check("routing: result found in pair out dir",
          state == "done" and result["details"]["answer"] == "a")
    # spool_layout mapping incl malformed/absent origin
    layout = B.spool_layout
    check("routing: malformed origin -> default",
          layout.handler_for_origin("bad origin!")["id"] == "bidipoqo")
    check("routing: absent origin -> default",
          layout.handler_for_origin(None)["id"] == "bidipoqo")
    check("routing: bownser-mention -> own handler",
          layout.handler_for_origin("bownser-mention")["id"]
          == "bownser-mention")


def main():
    test_routing()
    test_policy()
    test_submit_chain()
    test_aggregate()
    test_continue()
    test_status_and_wait()
    print("\n%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
