# tests

run: `python3 tests/test-harness.py` (includes hook supervisor +
reconciliation cadence against a stub bridge)
run: `python3 tests/test-bridge.py` (fake hub incl. sse endpoint;
sync round trip plus daemon: pending pull, spool-change push,
single-instance refusal, reconnect refetch, kill switches)
run: `python3 tests/test-service.py` (stubs fastapi, which only lives
in the ec2 venv, and calls the service endpoint coroutines directly;
covers the /status auth matrix — ui session and machine bearer,
chain aggregation/policy, and bridge sse auth/backlog/emit/heartbeat)
run: `~/workspace/casu-mcp/.venv/bin/python tests/test-passkey.py`
(passkey sign-in + enrollment, spec in `tests/spec/bidipoqo-passkey.ptest`;
needs a python with cryptography>=42 — a service requirement that is
not in the vm system python — stubs fastapi like test-service.py and
drives the endpoints with a software authenticator: session-gated
enrollment at both steps, login mints the passcode's cookie, wrong
origin/uv/replay/signCount-clone/expired-challenge generic 401,
corrupt registry 503, passcode fallback intact)
run: `python3 tests/test-connector.py` (connector chaining: policy,
submit turn-1 linkage, local aggregation, continue + refusals;
temp spool, real harness signing)
run: `python3 tests/test-chain-scan.py` (needs/failed wake detection:
dedupe, unsigned refusal, stale guard, cap/deadline failure)
run: `python3 tests/test-reconcile.py` (handler reconciliation phase 0:
registry, cmd-match, restart budget + alert dedupe, kill switches,
dry-run, locality, health definitions, hook alert wake)

serves a test payload from a local http server and maps
`test.casuconsulto.click` to 127.0.0.1 with curl `--resolve`, so the
host check passes and the download path is exercised for real. nothing
here weakens the host check.

covers:

- freeform happy path: sign, verify, payload returned
- rejection: host `casuconsulto.click.evil.com`, `example.com`,
  `evilcasuconsulto.click` (no dot) — all rejected before download
- rejection: tampered manifest (bad signature)
- rejection: expired event
- rejection: replayed id (second use fails)
- rejection: unknown job type
- rejection: timestamp too far in the future
- sign cli end to end: sign writes an event file, verify accepts it
- hook script: dry run stays silent and keeps the file, live run wakes
  and claims the file to processing/, empty spool stays silent
- worker: freeform through the script worker writes an error result
  (agent worker only), deploy-wordspace dry run validates without
  deploying

all state is in temp dirs. the real `~/hooks/spool/` and
`~/hooks/state/` are not touched by these tests.
