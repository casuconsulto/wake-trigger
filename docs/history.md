# wake-trigger — history / design notes

dated notes moved out of the README in the newcomer readme pass.
design records proper live in `../SPEC.md` and the other files in
this directory (`multiturn-tool-calling.md`,
`push-transport-sketch.md`, `boundary-map.md`, …). names: oz is the
owner, tacitus is his ai agent, bidipoqo is the web submission
service, "the ec2 box" is one of oz's servers.

## bridge (ec2 api to vm), push transport phase 1, dec 11 2026

the spool lives on the agent vm and the bidipoqo api runs on the ec2
box, mounted under /bidipoqo on the general-purpose api router
(`https://api.casuconsulto.click/bidipoqo`), so the web form's events
cannot land in `~/hooks/spool/in/` directly. `bridge/bridge.py
daemon` holds the api's sse stream (`/api/bidipoqo/bridge/events`)
and pulls on `pending` frames, pushing results on spool change; the
hook pass supervises it and runs `bridge/bridge.py sync` as 30s
reconciliation behind it, claim-first so connector jobs never wait
on a sync round trip. see `push-transport-sketch.md`. the api used to
run on vercel as hub serverless functions; it moved to the ec2 box
dec 9 2026, because the hub hit vercel's hobby 12-function cap.

bridge mechanics as recorded: pull is `GET
https://api.casuconsulto.click/bidipoqo/api/bidipoqo/pending`
(bearer token) returning `{ok, events: [...]}`, each event
atomic-written to `~/hooks/spool/in/<id>.json`, then `POST
/api/bidipoqo/claim {id}`. push posts result files to
`/api/bidipoqo/result {id, result}` whenever their content hash
changes, enriched with chain/origin from the signed processing
event; chain continuation starts are reported to
`/api/bidipoqo/chain-turn`. the lock is
`~/hooks/state/wake-trigger/bridge.lock` (flock). failure budget
~10s, errors to stderr only. `tests/test-bridge.py` drives it against
a local fake hub (26 checks at time of writing).

## chaining (dec 11, 2026)

chaining is a service feature, not a per-consumer convention: a
worker turn that needs something it cannot do returns `done: false`
with a `needs` block + `proof`; the main agent is woken, executes it
with its own tools, and submits a continuation turn; the worker
verifies the proof and finishes or needs again. every job is turn 1
of a chain named by its id, linkage in the signed `manifest.chain`,
origin keying chains by consumer. turn cap + deadline are service
config (default 10 / 3600s, per-origin overrides, submit requests
only tighten); expiry fails the chain naming where it stalled. the
wake polls spool state (`hooks/chain-scan.py`, deduped once per
chain+turn), never trusting completion handoffs. design record +
consumer contract: `multiturn-tool-calling.md`.

## deploy-wordspace pathway

the `deploy-wordspace` worker's script pathway predates oz's
deployment driver, through which deployments now go, and the worker
has not been rewired to it yet. the artifact export itself is still
an agent step; there is no cli for it.
