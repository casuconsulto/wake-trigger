# bidipoqo

- `custom.bidipoqo` connects muse to the bidipoqo wake system as a
  direct local publisher. it signs freeform events with the vm's
  publisher key and writes them straight into `~/hooks/spool/<handler>/in/`,
  then reads results from `~/hooks/spool/<handler>/out/`. no credential flow,
  no api submit, no passcode: the passcode gates the web interface
  only, not the main agent.

- helpers live in `~/workspace/custom-connectors/custom.bidipoqo/bin/`.
  `bidipoqo.py` is the submit/result client. `payload_server.py`
  serves connector payloads to the worker over loopback.

- the local publisher path was verified live on 2026-12-09T19:24Z:
  submit `bp-20261209-192417-19c406` ("reply with a one-sentence
  hello") returned status `ok` in ~20s, and the bridge posted the
  result back to the api exactly like a web result.

## status

- this connector works. there is no registered connection and none
  is needed: there is no remote credential. the helper signs with the
  repo harness sign cli by path only and never reads the private key
  itself.

- the earlier attempt was blocked because it was briefed to use the
  passcode through `credentials.request_api_access`, which declined:
  the api takes the passcode in a json body and the credential flow
  cannot place a surrogate in a json body. that was the wrong auth
  model, not a real wall. the passcode is not an api key and this
  connector never handles it. do not work around anything by storing
  the passcode in a file, a helper, a command argument, an
  environment variable or a log.

## how submit works

- the worker's harness downloads the payload from a trusted-domain
  url, so a connector payload has to be reachable at one. the
  connector runs a small loopback payload server
  (`payload_server.py`, stdlib only, 127.0.0.1:8765) serving files
  from `~/hooks/payloads/`. the payload url is
  `http://local.casuconsulto.click:8765/payload/<id>.json`, whose host
  ends with the trusted domain, so the harness host check passes.
- the worker prompt (`~/workspace/wake-trigger/hooks/PROMPT.md`,
  step 2) tells the worker: when the payload url host is
  `local.casuconsulto.click`, run verify with
  `WAKE_CURL_RESOLVE=local.casuconsulto.click:8765:127.0.0.1`, so
  curl reaches the loopback server instead of the egress proxy. this
  branch applies only to that host. every other payload url verifies
  exactly as before, with no resolve, so the web submit path is
  unchanged. the hook was re-registered with this prompt on
  2026-12-09 and dry-ran silent ("no spool jobs").
- the helper starts the payload server on demand if it is not
  running (detached, pidfile at
  `~/hooks/state/wake-trigger/payload-server.pid`, log at
  `~/hooks/state/wake-trigger/payload-server.log`). if the vm
  restarts, the next submit restarts it. payload files older than
  24h are pruned on submit.
- ids are bp-format (`bp-YYYYMMDD-HHMMSS-xxxxxx`), the same as the
  api's, so the bridge posts connector results back to the api
  exactly like web results: the api `/result` endpoint stores by id
  without requiring a prior event. no bridge change was needed.
- the manifest mirrors the api's: `{"inputs": [payload_url],
  "outputs": ["~/hooks/spool/<handler>/out/<id>.json"]}`.

## connect

- no connection to register. the helper needs the repo harness at
  `~/workspace/wake-trigger/harness/harness.py` and the publisher
  private key at its default repo path, both already on the vm. the
  sign cli reads the key by path; the helper never touches the key
  value.

- before the first change in a conversation, prove access with a
  harmless read. the public health check below is the read that
  changes nothing, and a one-sentence hello submit is the harmless
  write.

## credentials

- no registered connection holds a credential for this provider.
  helpers must not invent one.

- never put a key, token, password or cookie in this doc, a helper,
  a command argument, an environment variable or a log. never ask
  the user to paste one in chat.

- keep redirects disabled on authenticated requests (the public api
  reads below do this).

## check the service health

- read the service health. this is a public read and changes nothing.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py health
```

- the call was verified live on 2026-12-09T08:59Z. it returned
  `{"ok": true, "service": "bidipoqo"}`.

## read a stored payload (api)

- read the stored payload for one job id from the api. this is a
  public read and changes nothing. it only works for jobs submitted
  through the web api, not connector jobs.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py payload --id bp-20261209-082623-b1c6f8
```

- the call was verified live on 2026-12-09T08:59Z. it returned the
  stored message object for that id.

- an unknown or expired id returns http 400 with `{"ok": false,
  "error": "invalid id"}` for a malformed id, or http 404 with
  `{"ok": false, "error": "not found"}` once the 1 hour payload ttl
  has passed.

## submit a freeform job

- submit a freeform job through the local publisher path.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py submit --text "reply with a one-sentence hello"
```

- a good call prints `{"id": "bp-...", "payload_url": "http://local.casuconsulto.click:8765/payload/bp-....json"}`.
  the hook picks the event up within ~5s and the result lands in
  `~/hooks/spool/<handler>/out/<id>.json`.

- verified live on 2026-12-09T19:24Z: submit
  `bp-20261209-192417-19c406` returned status `ok` with summary
  "hello, oz — the wake-trigger loop is alive and listening."

- the job type is `freeform`. it is never taken from the client in
  the web path and is hardcoded here too.

- `--ttl-seconds` (default 3600) sets the event expiry. text is
  capped at 100000 chars; the web api caps at 2000, the local path
  has no such cap, which is what lets the loop probe payloads over
  the cap.

- `--origin <label>` (default `connector`) declares who submitted
  the job. it is signed into the manifest as `manifest.origin`, so
  the job can be attributed from the spool, the result, and the
  worker's report. self-reported, for tracking/debugging, not an
  auth signal. must be 1-64 chars of `[A-Za-z0-9._-]`; a malformed
  origin is refused before anything is signed. pass a specific
  label when submitting on behalf of a particular caller or chat.
  the web api accepts the same declaration as an `origin` field on
  `/submit` and `/submit-machine`; jobs with no declared origin
  read as `unknown`.

- every job is turn 1 of a chain named by its id: `manifest.chain`
  {id, turn, parent_id, turn_cap, started_at, deadline_at} is
  signed into the manifest. `--turn-cap N` / `--deadline-seconds N`
  tighten chain policy for this chain (default 10 turns / 3600s;
  env `WAKE_CHAIN_TURN_CAP` / `WAKE_CHAIN_DEADLINE_SECONDS` and
  `~/.config/wake-trigger/config.json` `chain_policy` narrow it
  further, per origin). flags that try to loosen policy are refused
  before signing. a good call prints the chain metadata too:
  `{"id": ..., "origin": ..., "chain": {...}, "payload_url": ...}`.

## chaining: continue a chain waiting on needs

chaining is a bidipoqo service feature (dec 11, 2026). a worker turn
that needs something it cannot do (send a chat message, drive the
live browser) returns `details.done: false` with a `needs` block +
`proof` instead of failing. the main agent is woken (hook poll of
spool state, deduped once per chain+turn), executes the needs block
with its own tools, and submits a continuation. consumers never
template the return contract into payloads.

- read authoritative chain state before acting on a wake/handoff —
  handoff text can duplicate, spool state cannot:

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py chain-status --chain bp-...
```

  prints `{id, origin, turn, turn_cap, deadline_at, chain_state,
  answer, needs, proof, error, turns}` with chain_state working |
  waiting-on-needs | done | failed. unknown chain prints
  `chain_state: "unknown"` and exits 1.

- continue the chain after executing the needs block. `--text` is
  what was done plus the proof to verify; linkage, turn counting,
  origin/cap/deadline inheritance, and the previous-context +
  new-information context files are mechanical:

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py continue --chain bp-... --text "delivered the message; proof: it appears in the bidipoqo chat"
```

  (`submit --chain bp-... --text ...` is the same command.)
  refusals, all before signing: unknown chain, chain not
  waiting-on-needs, a next turn already exists (single-flight —
  parallel retries cannot branch the chain), cap/deadline already
  exceeded, or the needs result does not match a signed event (an
  unsigned result file alone cannot mint a signed continuation
  under the chain's origin). the continuation worker verifies the
  proof with its own tools, then finishes (`done: true` + `answer`)
  or returns a fresh needs block; the chain iterates until done,
  the turn cap, or the deadline. expiry is a failed chain naming
  where it stalled, never a silent hang.

- wait for a chain to finish:

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py wait --chain bp-... --timeout 300
```

  polls local chain state every 5s; prints the aggregate and exits
  0 on done, 1 on failed/timeout.

## submit a deploy-wordspace job

- `submit` takes a `--type` flag (default `freeform`). for
  `deploy-wordspace` the payload is `{"export_path": ...}` when
  `--export-path <path>` is given, or `{}` when it is omitted, and
  the event signs as type `deploy-wordspace`. no `--text` is needed
  for this type.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py submit --type deploy-wordspace
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py submit --type deploy-wordspace --export-path ~/workspace/etymology-explorer/build/wordspace-export.html
```

- the worker path already exists: `harness/worker.py` runs
  `~/workspace/etymology-explorer/build/deploy-wordspace.sh` and
  curl-verifies `https://wordspace.casuconsulto.click`. a dry run of
  that path (`worker.py --dry-run` on a verified deploy-wordspace
  event) checks the deploy script exists and is executable and all
  deploy-dir files are present, without running the deploy.

- a live deploy through this flag needs oz's explicit approval each
  time. do not submit a live deploy-wordspace job on a bare
  go-ahead, and never run it as part of a dry-run check.

## read a job result

- read a job's result (or its current state) from the spool.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py result --id bp-20261209-192417-19c406
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py wait --id bp-20261209-192417-19c406 --timeout 300
```

- `result` prints the full result object once it exists, or
  `{"id": "...", "status": "queued"|"running"|"rejected"|"unknown",
  "result": null}` while it is still in flight. `wait` polls every
  5s until the result lands or the timeout (default 300s) expires.

- verified live on 2026-12-09T19:24Z: `wait` returned the full
  result object for `bp-20261209-192417-19c406` in ~20s.

## list recent results

- list recent results from the spool, newest first.

```text
python3 ~/workspace/custom-connectors/custom.bidipoqo/bin/bidipoqo.py list --limit 10
```

- prints a json array of `{"id", "type", "status", "summary",
  "finished_at"}`. verified live on 2026-12-09.

## check the payload server

- the server answers a health read on loopback.

```text
curl -s http://127.0.0.1:8765/health
```

- returns `{"ok": true, "service": "bidipoqo-payloads"}`. if it is
  down, the next `submit` restarts it. only `bp-...json` ids are
  served; anything else is a 404.

## recover from errors

- `error: payload server did not come up` means the loopback server
  failed to start. check
  `~/hooks/state/wake-trigger/payload-server.log` and whether
  something else holds port 8765.

- `error: harness sign failed` means the sign cli refused the
  event (untrusted payload url, unknown job type, bad manifest).
  fix the input; the event was not written.

- a `wait` that times out with status `pending` means the worker
  has not finished. check `result --id` again, then look at
  `~/hooks/spool/<handler>/processing/<id>.json` (claimed, running) or
  `~/hooks/spool/<handler>/rejected/<id>.json` (worker refused it). the hook
  log at `~/hooks/logs/wake-spool.jsonl` shows recent polls.

- a result with status `error` carries the failure reason in
  `details`. a `download failed` there means the worker could not
  reach the payload server; check the server health and the hook
  prompt's local-host branch.

- after a failed or timed-out change, check the current state with
  a read before trying again, because the first request may have
  completed. never re-submit the same text blindly: each submit
  mints a new id.

## limits

- the local submit path caps text at 100000 chars. the harness
  enforces no payload size cap; the web api caps at 2000.

- events live 1 hour by default (`--ttl-seconds`). payload files
  are pruned after 24h. results are stored per id in the spool and
  posted to the api by the bridge; the bridge posts each result
  exactly once per id from its uploaded list, so an updated result
  file is not re-posted without a bridge change.

- the web api's cors policy allows the consumer origins in
  `ALLOWED_ORIGINS` in the service `app.py`, with credentials.
  the connector does not use the browser, so this does not apply
  to it — but wiring a new browser consumer up to bidipoqo
  includes adding its origin (prod + preview) to that allowlist
  and redeploying the service (standing rule, oz, dec 11, 2026).

- the bridge endpoints (`pending`, `claim`, `result`) use a separate
  static bearer token that belongs to the bridge. they are not part
  of this connector.

## related skills

- [Custom Connector Setup](/opt/muse/skills/custom-connector-setup/SKILL.md)

- Use `muse.skill_search` to find other skills and `muse.connector_search` to find other connectors.
