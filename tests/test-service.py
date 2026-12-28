#!/usr/bin/env python3
"""tests for the bidipoqo api service (service/app.py). run: python3 tests/test-service.py

fastapi is not installed on the vm (it lives in the ec2 venv), so this
suite stubs the fastapi/starlette surface app.py touches -- route
decorators, JSONResponse, CORSMiddleware -- and then calls the endpoint
coroutines directly with fake requests. that exercises the real auth
and status logic (the part that changed: /status accepts the machine
bearer alongside the ui session) without a server. all state is in a
temp dir via BIDIPOQO_DATA_DIR; the real service db is not touched.
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PY = os.path.join(ROOT, "service", "app.py")
MACHINE_TOKEN = "test-machine-token"
BRIDGE_TOKEN = "test-bridge-token"
JOB_ID = "bp-20261212-011511-dac5e4"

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


class FakeJSONResponse:
    """stand-in for starlette JSONResponse: keeps status + body + headers."""

    def __init__(self, status_code=200, content=None):
        self.status_code = status_code
        self.content = content
        self.headers = {}


class FakeStreamingResponse:
    """stand-in for starlette StreamingResponse: keeps the body iterator."""

    def __init__(self, content=None, media_type=None, headers=None):
        self.status_code = 200
        self.body_iterator = content
        self.media_type = media_type
        self.headers = headers or {}


class FakeFastAPI:
    """stand-in for FastAPI: decorators register nothing, return the fn."""

    def __init__(self, **kwargs):
        pass

    def add_middleware(self, *args, **kwargs):
        pass

    def _route(self, *args, **kwargs):
        def deco(fn):
            return fn

        return deco

    get = post = api_route = middleware = on_event = _route


def install_stubs():
    """put fake fastapi/starlette modules in sys.modules before import."""
    fastapi = types.ModuleType("fastapi")
    fastapi.FastAPI = FakeFastAPI
    fastapi.Request = object
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = FakeJSONResponse
    responses.StreamingResponse = FakeStreamingResponse
    starlette = types.ModuleType("starlette")
    cors = types.ModuleType("starlette.middleware.cors")
    cors.CORSMiddleware = object
    middleware = types.ModuleType("starlette.middleware")
    sys.modules.update(
        {
            "fastapi": fastapi,
            "fastapi.responses": responses,
            "starlette": starlette,
            "starlette.middleware": middleware,
            "starlette.middleware.cors": cors,
        }
    )


class FakeRequest:
    """the request surface the endpoints read: headers, cookies, query, body."""

    def __init__(self, headers=None, cookies=None, query=None, body=None):
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.cookies = cookies or {}
        self.query_params = query or {}
        self._body = json.dumps(body).encode("utf-8") if body is not None else b""
        self.disconnected = False

    async def body(self):
        """raw request body bytes, as starlette's Request.body returns."""
        return self._body

    async def is_disconnected(self):
        """sse stream poll point; tests flip .disconnected to end a stream."""
        return self.disconnected


def load_app(data_dir):
    """import service/app.py as a module with test env in place."""
    os.environ["BIDIPOQO_DATA_DIR"] = data_dir
    os.environ["BIDIPOQO_SUBMIT_TOKEN"] = MACHINE_TOKEN
    os.environ["BIDIPOQO_BRIDGE_TOKEN"] = BRIDGE_TOKEN
    os.environ["BIDIPOQO_UI_SECRET"] = "test-ui-secret"
    install_stubs()
    spec = importlib.util.spec_from_file_location("bidipoqo_service_app", APP_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    """run the /status auth matrix against the real endpoint coroutine."""
    with tempfile.TemporaryDirectory() as data_dir:
        app = load_app(data_dir)
        status = app.status

        def call(headers=None, cookies=None, job_id=JOB_ID):
            req = FakeRequest(headers=headers, cookies=cookies, query={"id": job_id})
            return asyncio.run(status(req))

        machine = {"Authorization": "Bearer " + MACHINE_TOKEN}

        # handler routing (phase 2 partition b): manifest outputs name
        # the per-handler spool dir; specific origin wins, rest default.
        check("handler: pair-terminal routes to pair dir",
              app.handler_for_origin("pair-terminal") == "pair-terminal")
        check("handler: bownser-mention routes to its dir",
              app.handler_for_origin("bownser-mention") == "bownser-mention")
        check("handler: unknown origin defaults",
              app.handler_for_origin("hardchats") == "bidipoqo")
        check("handler: absent origin defaults",
              app.handler_for_origin(None) == "bidipoqo")
        os.environ["BIDIPOQO_HANDLER_ORIGINS"] = json.dumps(
            {"hardchats": "hardchats", "bad": "../escape"})
        check("handler: env table merges over defaults",
              app.handler_for_origin("hardchats") == "hardchats"
              and app.handler_for_origin("pair-terminal") == "pair-terminal")
        check("handler: malformed env handler refused",
              app.handler_for_origin("bad") == "bidipoqo")
        del os.environ["BIDIPOQO_HANDLER_ORIGINS"]

        # no result stored yet: machine bearer polls pending
        resp = call(headers=machine)
        check(
            "machine bearer: status pending",
            resp.status_code == 200
            and resp.content["status"] == "pending"
            and resp.content["result"] is None
            and resp.content["chain_state"] == "working",
            repr(resp.content),
        )

        # wrong / missing credentials still 401
        resp = call(headers={"Authorization": "Bearer wrong-token"})
        check("wrong bearer: 401", resp.status_code == 401, repr(resp.content))
        resp = call()
        check("no auth: 401", resp.status_code == 401, repr(resp.content))
        resp = call(cookies={"bidipoqo_session": "not-a-session"})
        check("bogus session cookie: 401", resp.status_code == 401, repr(resp.content))

        # ui session still works, cookie and bearer forms
        session = app.sign_session(int(time.time() * 1000) + 60_000)
        resp = call(cookies={"bidipoqo_session": session})
        check(
            "ui session cookie: status pending",
            resp.status_code == 200 and resp.content["status"] == "pending",
            repr(resp.content),
        )
        resp = call(headers={"Authorization": "Bearer " + session})
        check(
            "ui session bearer: status pending",
            resp.status_code == 200 and resp.content["status"] == "pending",
            repr(resp.content),
        )

        # machine auth passes the gate, then id validation still applies
        resp = call(headers=machine, job_id="not-an-id")
        check("machine bearer + bad id: 400", resp.status_code == 400, repr(resp.content))

        # stored error result comes back to the machine poller verbatim
        result = {"status": "error", "summary": "safety check refused", "details": {}}
        conn = app.db()
        app.kv_set(conn, "results", JOB_ID, json.dumps(result))
        conn.close()
        resp = call(headers=machine)
        check(
            "machine bearer: error result returned",
            resp.status_code == 200
            and resp.content["status"] == "error"
            and resp.content["result"] == result,
            repr(resp.content),
        )

        # ok result with details.answer (the /ai extraction contract)
        ok_id = "bp-20261212-020000-abc123"
        ok_result = {
            "status": "ok",
            "summary": "the answer",
            "details": {"answer": "the answer", "done": True},
        }
        conn = app.db()
        app.kv_set(conn, "results", ok_id, json.dumps(ok_result))
        conn.close()
        resp = call(headers=machine, job_id=ok_id)
        check(
            "machine bearer: ok result with details.answer",
            resp.status_code == 200
            and resp.content["status"] == "ok"
            and resp.content["result"]["details"]["answer"] == "the answer",
            repr(resp.content),
        )

        # origin: declared submitter label, validated, signed into the
        # manifest. clean_origin: absent/null -> None (unknown, old
        # clients unaffected), well-formed -> itself, malformed -> False.
        check(
            "clean_origin absent/null is None",
            app.clean_origin(None) is None,
        )
        check(
            "clean_origin well-formed passes",
            app.clean_origin("hardchats") == "hardchats"
            and app.clean_origin("bidipoqo-page") == "bidipoqo-page",
        )
        check(
            "clean_origin malformed is False",
            app.clean_origin("") is False
            and app.clean_origin("has space") is False
            and app.clean_origin("x" * 65) is False
            and app.clean_origin(42) is False,
        )

        # submit-machine threads origin into the signed manifest;
        # absent origin leaves the manifest without the field.
        # signing needs the publisher key: point at the repo key when
        # present (it is gitignored, so a fresh fork may not have it).
        key_path = os.path.join(ROOT, "keys", "publisher-private.pem")
        if os.path.isfile(key_path):
            os.environ["BIDIPOQO_PUBLISHER_PRIVATE_KEY"] = key_path

            def machine_submit(body):
                req = FakeRequest(headers=machine, body=body)
                return asyncio.run(app.submit_machine(req))

            def stored_manifest(event_id):
                conn = app.db()
                raw = app.kv_get(conn, "events", event_id)
                conn.close()
                return json.loads(raw)["manifest"]

            resp = machine_submit({"text": "hello", "origin": "hardchats"})
            check(
                "submit-machine with origin: ok, manifest carries it",
                resp.status_code == 200
                and stored_manifest(resp.content["id"]).get("origin") == "hardchats",
                repr(resp.content),
            )
            resp = machine_submit({"text": "hello again"})
            check(
                "submit-machine without origin: ok, no origin field",
                resp.status_code == 200
                and "origin" not in stored_manifest(resp.content["id"]),
                repr(resp.content),
            )
            resp = machine_submit({"text": "hello", "origin": "bad origin!"})
            check(
                "submit-machine malformed origin: 400, nothing queued",
                resp.status_code == 400,
                repr(resp.content),
            )
        else:
            print("SKIP: submit-machine origin signing (no publisher key)")


        # ---- chaining: linkage, aggregation, cap/deadline, re-post ----
        bridge = {"Authorization": "Bearer " + BRIDGE_TOKEN}

        def bridge_post(fn, body):
            return asyncio.run(fn(FakeRequest(headers=bridge, body=body)))

        if os.path.isfile(key_path):
            # submit stamps manifest.chain turn 1 + policy; status working
            resp = machine_submit({"text": "chain me", "origin": "hardchats"})
            chain_id = resp.content["id"]
            manifest = stored_manifest(chain_id)
            check(
                "submit stamps manifest.chain turn 1, cap 10",
                manifest["chain"]["id"] == chain_id
                and manifest["chain"]["turn"] == 1
                and manifest["chain"]["parent_id"] is None
                and manifest["chain"]["turn_cap"] == 10
                and manifest["chain"]["deadline_at"] > manifest["chain"]["started_at"],
                repr(manifest),
            )
            resp = call(headers=machine, job_id=chain_id)
            check(
                "status on original id: working, chain labeled by origin",
                resp.content["chain_state"] == "working"
                and resp.content["status"] == "pending"
                and resp.content["chain"]["origin"] == "hardchats"
                and resp.content["chain"]["turn"] == 1,
                repr(resp.content),
            )
            chain1 = manifest["chain"]
            needs_result = {
                "id": chain_id, "status": "ok", "summary": "needs delivery",
                "details": {"origin": "hardchats", "chain": chain1,
                            "done": False,
                            "needs": {"deliver": {"chat": "bidipoqo",
                                                   "message": "hi"}},
                            "proof": "message appears in chat"}}
            resp = bridge_post(app.result, {"id": chain_id,
                                            "result": needs_result,
                                            "chain": chain1,
                                            "origin": "hardchats"})
            check("bridge result post with chain: ok", resp.status_code == 200,
                  repr(resp.content))
            resp = call(headers=machine, job_id=chain_id)
            check(
                "needs turn: waiting-on-needs, legacy needs, needs+proof surfaced",
                resp.content["chain_state"] == "waiting-on-needs"
                and resp.content["status"] == "needs"
                and resp.content["needs"]["deliver"]["message"] == "hi"
                and resp.content["proof"] == "message appears in chat"
                and resp.content["answer"] is None,
                repr(resp.content),
            )
            # continuation turn reported started: working, legacy needs
            cont_id = "bp-20261212-030000-def456"
            chain2 = dict(chain1, turn=2, parent_id=chain_id)
            resp = bridge_post(app.chain_turn, {"id": cont_id, "chain": chain2,
                                                "origin": "hardchats"})
            check("bridge chain-turn report: ok", resp.status_code == 200,
                  repr(resp.content))
            resp = call(headers=machine, job_id=chain_id)
            check(
                "continuation working: chain_state working, legacy needs",
                resp.content["chain_state"] == "working"
                and resp.content["status"] == "needs"
                and resp.content["chain"]["turn"] == 2,
                repr(resp.content),
            )
            done_result = {
                "id": cont_id, "status": "ok", "summary": "done",
                "details": {"origin": "hardchats", "chain": chain2,
                            "done": True, "answer": "final answer"}}
            bridge_post(app.result, {"id": cont_id, "result": done_result,
                                     "chain": chain2, "origin": "hardchats"})
            resp = call(headers=machine, job_id=chain_id)
            check(
                "continuation done: done + final answer on original id",
                resp.content["chain_state"] == "done"
                and resp.content["status"] == "ok"
                and resp.content["answer"] == "final answer"
                and resp.content["result"]["id"] == cont_id,
                repr(resp.content),
            )
            resp = call(headers=machine, job_id=cont_id)
            check(
                "status by turn id resolves to the chain",
                resp.content["chain_state"] == "done"
                and resp.content["chain"]["id"] == chain_id,
                repr(resp.content),
            )
            # earliest done wins: a later done turn cannot flap the answer
            late_id = "bp-20261212-030100-aaa111"
            chain3 = dict(chain1, turn=3, parent_id=cont_id)
            bridge_post(app.result, {
                "id": late_id, "chain": chain3, "origin": "hardchats",
                "result": {"id": late_id, "status": "ok", "summary": "late",
                           "details": {"done": True, "answer": "wrong"}}})
            resp = call(headers=machine, job_id=chain_id)
            check(
                "earliest done wins over later done turn",
                resp.content["answer"] == "final answer",
                repr(resp.content),
            )
            # re-post with changed content replaces the stored turn
            resp = machine_submit({"text": "repost me", "origin": "hardchats",
                                   "chain": {"turn_cap": 3,
                                             "deadline_seconds": 600}})
            repost_id = resp.content["id"]
            rmanifest = stored_manifest(repost_id)
            check(
                "requested tighter chain policy honored",
                rmanifest["chain"]["turn_cap"] == 3,
                repr(rmanifest),
            )
            rchain = rmanifest["chain"]
            bridge_post(app.result, {
                "id": repost_id, "chain": rchain, "origin": "hardchats",
                "result": {"id": repost_id, "status": "ok", "summary": "v1",
                           "details": {"done": False,
                                       "needs": {"x": 1}}}})
            bridge_post(app.result, {
                "id": repost_id, "chain": rchain, "origin": "hardchats",
                "result": {"id": repost_id, "status": "ok", "summary": "v2",
                           "details": {"done": True, "answer": "v2 answer"}}})
            resp = call(headers=machine, job_id=repost_id)
            check(
                "re-posted result replaces turn (bridge hash re-post)",
                resp.content["chain_state"] == "done"
                and resp.content["answer"] == "v2 answer",
                repr(resp.content),
            )
            # looser-than-config policy request rejected
            resp = machine_submit({"text": "too loose",
                                   "chain": {"turn_cap": 999}})
            check("looser chain policy request: 400",
                  resp.status_code == 400, repr(resp.content))
            # per-origin service config narrows the ceiling
            os.environ["BIDIPOQO_CHAIN_ORIGIN_POLICY"] = json.dumps(
                {"hardchats": {"turn_cap": 3, "deadline_seconds": 900}})
            resp = machine_submit({"text": "policy", "origin": "hardchats"})
            check(
                "per-origin policy: hardchats cap 3 from service config",
                stored_manifest(resp.content["id"])["chain"]["turn_cap"] == 3,
                repr(resp.content),
            )
            resp = machine_submit({"text": "policy", "origin": "hardchats",
                                   "chain": {"turn_cap": 5}})
            check("request above per-origin ceiling: 400",
                  resp.status_code == 400, repr(resp.content))
            del os.environ["BIDIPOQO_CHAIN_ORIGIN_POLICY"]

        # cap expiry: needs at the cap reads failed, naming the stall
        cap_id = "bp-20261212-040000-ca9001"
        cap_chain = {"id": cap_id, "turn": 1, "parent_id": None,
                     "turn_cap": 1, "started_at": "2026-12-12T04:00:00Z",
                     "deadline_at": "2999-01-01T00:00:00Z"}
        bridge_post(app.result, {
            "id": cap_id, "chain": cap_chain, "origin": "hardchats",
            "result": {"id": cap_id, "status": "ok", "summary": "needs",
                       "details": {"done": False, "needs": {"x": 1}}}})
        resp = call(headers=machine, job_id=cap_id)
        check(
            "cap expiry: failed naming turn cap stall, legacy error",
            resp.content["chain_state"] == "failed"
            and resp.content["status"] == "error"
            and "turn cap 1" in resp.content["error"],
            repr(resp.content),
        )
        # deadline expiry: needs past deadline reads failed
        dl_id = "bp-20261212-040100-d10001"
        dl_chain = {"id": dl_id, "turn": 1, "parent_id": None,
                    "turn_cap": 10, "started_at": "2020-01-01T00:00:00Z",
                    "deadline_at": "2020-01-01T01:00:00Z"}
        bridge_post(app.result, {
            "id": dl_id, "chain": dl_chain, "origin": "hardchats",
            "result": {"id": dl_id, "status": "ok", "summary": "needs",
                       "details": {"done": False, "needs": {"x": 1}}}})
        resp = call(headers=machine, job_id=dl_id)
        check(
            "deadline expiry: failed naming deadline stall",
            resp.content["chain_state"] == "failed"
            and "deadline" in resp.content["error"],
            repr(resp.content),
        )
        # error turn: failed with the turn's summary
        err_id = "bp-20261212-040200-e44001"
        err_chain = {"id": err_id, "turn": 1, "parent_id": None,
                     "turn_cap": 10, "started_at": "2026-12-12T04:02:00Z",
                     "deadline_at": "2999-01-01T00:00:00Z"}
        bridge_post(app.result, {
            "id": err_id, "chain": err_chain, "origin": "hardchats",
            "result": {"id": err_id, "status": "error",
                       "summary": "worker refused", "details": {}}})
        resp = call(headers=machine, job_id=err_id)
        check(
            "error turn: failed with summary",
            resp.content["chain_state"] == "failed"
            and resp.content["error"] == "worker refused",
            repr(resp.content),
        )
        # invalid chain metadata on result post: 400, nothing stored
        resp = bridge_post(app.result, {
            "id": "bp-20261212-040300-bad001",
            "chain": {"id": "bad id!", "turn": 1},
            "result": {"status": "ok", "details": {"done": True}}})
        check("invalid chain on result post: 400",
              resp.status_code == 400, repr(resp.content))
        # aggregate_chain pure: working turn past deadline fails
        agg = app.aggregate_chain(
            ("bp-x", "hardchats", 10, 1000, 2000),
            [("bp-x", 1, {"status": "ok",
                          "details": {"done": False, "needs": {}}}, 1500),
             ("bp-y", 2, None, 1600)],
            now=3000)
        check(
            "aggregate: working turn past deadline failed naming turn",
            agg["state"] == "failed" and "turn 2" in agg["error"],
            repr(agg),
        )

        # ---- bridge push sse: auth, backlog, live emit, heartbeat ----
        resp = asyncio.run(app.bridge_events(FakeRequest()))
        check("bridge events no auth: 401", resp.status_code == 401,
              repr(getattr(resp, "content", resp)))
        resp = asyncio.run(app.bridge_events(
            FakeRequest(headers={"Authorization": "Bearer wrong-token"})))
        check("bridge events wrong token: 401", resp.status_code == 401,
              repr(getattr(resp, "content", resp)))

        async def sse_scenario():
            """drive one stream: connected, backlog, live emit, heartbeat, drop."""
            os.environ["BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS"] = "0.05"
            try:
                req = FakeRequest(headers=bridge)
                resp = await app.bridge_events(req)
                assert resp.status_code == 200, resp.status_code
                assert resp.media_type == "text/event-stream", resp.media_type
                stream = resp.body_iterator
                first = await asyncio.wait_for(stream.__anext__(), 2)
                assert first.startswith(": connected"), first
                # backlog: earlier submits in this suite are still
                # pending (nothing claimed them), so pending frames
                # arrive before any live emit. drain until heartbeat.
                backlog_ids = []
                while True:
                    chunk = await asyncio.wait_for(stream.__anext__(), 2)
                    if chunk.startswith(": heartbeat"):
                        break
                    assert chunk.startswith("event: pending"), chunk
                    backlog_ids.append(json.loads(chunk.split("data: ", 1)[1])["id"])
                # live emit via notify_pending (store_event's hook)
                app.notify_pending("bp-20261212-050000-live01")
                chunk = await asyncio.wait_for(stream.__anext__(), 2)
                assert "bp-20261212-050000-live01" in chunk, chunk
                # disconnect ends the generator and unregisters
                req.disconnected = True
                try:
                    while True:
                        await asyncio.wait_for(stream.__anext__(), 2)
                except StopAsyncIteration:
                    pass
                assert not app._bridge_subscribers, app._bridge_subscribers
                return backlog_ids
            finally:
                del os.environ["BIDIPOQO_BRIDGE_HEARTBEAT_SECONDS"]

        backlog = asyncio.run(sse_scenario())
        check("bridge events: connected + backlog + live emit + heartbeat + disconnect",
              isinstance(backlog, list), repr(backlog))

        if os.path.isfile(key_path):
            # store_event emits: a fresh submit while subscribed lands
            # as a pending frame carrying the new id
            async def store_emit_scenario():
                req = FakeRequest(headers=bridge)
                resp = await app.bridge_events(req)
                stream = resp.body_iterator
                await asyncio.wait_for(stream.__anext__(), 2)  # connected
                submitted = await app.submit_machine(FakeRequest(
                    headers=machine,
                    body={"text": "push me", "origin": "hardchats"}))
                new_id = submitted.content["id"]
                seen = []
                for _ in range(50):
                    chunk = await asyncio.wait_for(stream.__anext__(), 2)
                    if chunk.startswith("event: pending"):
                        seen.append(json.loads(chunk.split("data: ", 1)[1])["id"])
                        if new_id in seen:
                            break
                req.disconnected = True
                await stream.aclose()
                return new_id, seen

            new_id, seen = asyncio.run(store_emit_scenario())
            check("store_event emits pending frame with the new id",
                  new_id in seen, repr(seen))

        # machine token unset: machine auth fails closed, ui unaffected
        del os.environ["BIDIPOQO_SUBMIT_TOKEN"]
        resp = call(headers=machine)
        check("machine token unset: 401", resp.status_code == 401, repr(resp.content))
        resp = call(cookies={"bidipoqo_session": session})
        check(
            "machine token unset: ui still works",
            resp.status_code == 200,
            repr(resp.content),
        )

    print("%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
