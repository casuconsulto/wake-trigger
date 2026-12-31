# bidipoqo api — ec2 home

the bidipoqo poc api, moved off vercel onto the ec2 box, mounted
under `/bidipoqo` on the general-purpose api router
(`https://api.casuconsulto.click/bidipoqo`), because the hub hit
vercel's hobby 12-function cap and oz decided there is no need to
use vercel for this. the submission page lives on
`bidipoqo.casuconsulto.click` (served from the box by caddy, see
`deploy-page.sh`) and still on the hub at
`casuconsulto.click/bidipoqo/`; only the api moved.

## what it is

a javascript (bun) service (`app.mjs` + `passkey.mjs`, bun:sqlite
storage, node-crypto ed25519 signing — the same canonical signing
the harness verifies; ported 2026-12-31 from the fastapi `app.py` /
`passkey.py`, which stay in-tree and on the box as rollback with
`bidipoqo.service.pre-js-port`) with the same endpoints and
semantics as the old hub vercel implementation (`api/bidipoqo/*`,
since removed from the hub).
backend routes below; publicly they live under
`https://api.casuconsulto.click/bidipoqo` (caddy strips the
`/bidipoqo` prefix), so the public auth url is
`.../bidipoqo/api/bidipoqo/auth` and health is `.../bidipoqo/health`:

- `POST /api/bidipoqo/auth` — passcode → session cookie; `DELETE` logs out
- `POST /api/bidipoqo/submit` — authed. signs a **freeform** event
  (type hardcoded, never taken from the client) and queues it
- `POST /api/bidipoqo/submit-machine` — machine bearer
  (`BIDIPOQO_SUBMIT_TOKEN`, no session). same signing/storage as
  `/submit`, text cap 20000, for programmatic dispatchers
  - both submits accept an optional `origin` string in the body:
    a declared submitter label (e.g. `hardchats`, `bidipoqo-page`),
    1-64 chars of `[A-Za-z0-9._-]`, signed into the manifest as
    `manifest.origin` so the job can be attributed from the spool,
    result, and worker report. self-reported, for tracking, not an
    auth signal. absent = `unknown`; malformed = 400, nothing queued
  - both submits stamp `manifest.chain` (the job is turn 1 of a
    chain named by its id) and accept an optional tighter chain
    policy request `{"chain": {"turn_cap": N, "deadline_seconds": N}}`
    — requests may only tighten service config, never loosen it
- `GET /api/bidipoqo/payload?id=bp-...` — public. the stored payload
- `GET /api/bidipoqo/status?id=bp-...` — ui session or machine bearer.
  legacy per-job status pending | ok | needs | error, plus chain
  aggregation on the original id: `chain_state` working |
  waiting-on-needs | done | failed with `answer` / `needs` / `proof`
  / `error`. intermediate needs never reads as completion or
  failure; consumers post only on done/failed. the machine form
  lets a dispatcher that submitted via `/submit-machine` poll for
  the result it will deliver itself (the bouncer daemon's `/ai`
  command: the worker only answers, the daemon posts)
- `GET /api/bidipoqo/pending` — bridge. unclaimed signed events
- `GET /api/bidipoqo/bridge/events` — bridge. sse push stream
  (phase 1, dec 11, 2026): `pending` frame with the event id on
  every store, backlog on connect, 15s heartbeat. alias
  `GET /bridge/events`. the bridge daemon holds it open; ids only,
  signed events still move through pending/claim
- `POST /api/bidipoqo/claim` — bridge. claim an event id
- `POST /api/bidipoqo/result` — bridge. push a worker result back
  (hash re-posts replace a turn; chain turns aggregate server-side)
- `POST /api/bidipoqo/chain-turn` — bridge. report a chain
  continuation turn started, so status reads working
- `GET /health` — smoke test

payloads live at `https://api.casuconsulto.click/bidipoqo/api/bidipoqo/payload?id=...`.
host is `api.casuconsulto.click`, which passes the harness host check
(ends with `.casuconsulto.click`). cors allows the consumer origins
in `ALLOWED_ORIGINS` in `app.py` (hub page, submission page,
la.playa + its preview), with credentials. standing rule (oz,
dec 11, 2026): every project that uses bidipoqo from a browser
surface gets its origin (prod + preview) added to `ALLOWED_ORIGINS`
as part of wiring it up, then redeploy. the session cookie path is
`/bidipoqo`, so the browser sends it back on the public
`/bidipoqo/*` requests.

storage is sqlite (`data/bidipoqo.db`, ttl 3600 on payloads, events,
and results, pruned on access) — upstash kv replaced by a local db.
the vm bridge (`../bridge/bridge.py`) talks to this base url instead
of the hub; its `DEFAULT_BASE_URL` is
`https://api.casuconsulto.click/bidipoqo`. daemon mode holds the
bridge/events sse stream; sync mode is the reconciliation poll
behind it.

## config

env, or `/home/ubuntu/bidipoqo/.env` (mode 600, never in git) via the
systemd `EnvironmentFile`:

- `BIDIPOQO_UI_PASSCODE_HASH` — sha256 hex of the ui passcode (required)
- `BIDIPOQO_UI_PASSCODE` — plaintext passcode, fallback only
- `BIDIPOQO_UI_SECRET` — hmac secret for session cookies (falls back
  to the passcode hash, then the passcode)
- `BIDIPOQO_BRIDGE_TOKEN` — bearer token for the bridge endpoints (required)
- `BIDIPOQO_SUBMIT_TOKEN` — bearer token for the machine endpoints
  (`/submit-machine` + `/status` polling; optional, machine callers
  401 without it)
- `BIDIPOQO_PUBLISHER_PRIVATE_KEY` — path to the ed25519 publisher pem
  (default `./publisher-private.pem`, mode 600)
- `BIDIPOQO_PUBLIC_BASE` — public base for payload urls
  (default `https://api.casuconsulto.click/bidipoqo`)
- `BIDIPOQO_DATA_DIR` — sqlite dir (default `./data`)
- `BIDIPOQO_CHAIN_TURN_CAP` — default chain turn cap (default 10)
- `BIDIPOQO_CHAIN_DEADLINE_SECONDS` — default total chain deadline
  (default 3600)
- `BIDIPOQO_CHAIN_ORIGIN_POLICY` — json per-origin overrides, e.g.
  `{"hardchats": {"turn_cap": 3, "deadline_seconds": 900}}`; submit
  requests may only tighten these, never loosen
- `BIDIPOQO_HOST` / `BIDIPOQO_PORT` — bind (default `127.0.0.1:8004`;
  caddy terminates tls on public `:443` and proxies to `:8004` — the
  two ports must differ, or caddy proxies plaintext http back into
  its own tls listener and answers 400)

the service fails closed at startup if the passcode hash (or fallback
passcode), the bridge token, or the publisher key is missing or
unreadable.

## deploy

from the vm: `./deploy.sh` (full go-live) or `./deploy.sh --stage`
(code only, no restart). the script rsyncs the js (+ python rollback
files), transfers the publisher key by scp only if it is not already
on the box, writes `.env` only if absent (never clobbers an existing
one, never prints values), installs the bun-sized memory cap drop-in
(48M/128M; python-era 15M/80M) + systemd unit, restarts, and
smoke-tests `/bidipoqo/health`. caddy blocks (`/bidipoqo` path on
`api.casuconsulto.click`, file-server for `bidipoqo.casuconsulto.click`)
already live and are not touched. tests: `bun tests/test-service.mjs`
+ `bun tests/test-passkey.mjs` (python suites kept for the rollback).

the submission page is deployed separately: `./deploy-page.sh`
copies `bidipoqo/index.html` + the hub assets it references from the
taskitus repo, patches the backlink + og:url for the subdomain, and
rsyncs them to `/home/ubuntu/bidipoqo-page/`, where caddy serves them
at the root of `bidipoqo.casuconsulto.click`. the hub page at
`casuconsulto.click/bidipoqo/` is deployed with the hub
(`deploy-hub.sh`); both pages use the same api base.

it does not touch kinesys (`:8001`/`:8002`), gigglebitch api (`:8000`),
caddy's other blocks, or dns.

## history

- dec 9, 2026: built as a vercel serverless api on the hub (7 function
  files). the hub already had exactly 12 functions, so the deploy
  failed on the hobby cap. oz moved it here instead.
- the passcode hash and ui secret could not be read back from vercel
  (`vercel env pull` writes `[SENSITIVE]` for secret-type vars, and
  the rest api omits the value field for sensitive-type vars), so the
  go-live waits on those two values being supplied by the operator.
  the bridge token came from `~/.config/bidipoqo/bridge.json` on the
  vm and the publisher key from `keys/publisher-private.pem`.
