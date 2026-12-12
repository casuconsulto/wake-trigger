# wake-trigger

pub-sub wake so scripts can trigger work in muse. a publisher signs an
event, the event points at a payload on the configured trusted domain
(default `*.casuconsulto.click`), a hook polling a spool file every 5
seconds wakes tacitus, tacitus calls the harness to verify and extract
the payload, does the work, and writes the result back to a reply
spool. a doorbell, in other words, except the doorbell checks id, the
visitor is a json file, and nobody has to get up.

design is in `SPEC.md`. this readme is the how-to.

## what it is

- v1 uses a local spool file as the queue. no broker yet, that is v2.
  the queue is a directory. directories remain undefeated.
- events are signed with ed25519, not encrypted. what matters is proof
  the event came from oz, not secrecy. the envelope is transparent;
  the signature is the bouncer.
- the harness is verifier / extractor, not a tool gate. it checks the
  host first, downloads the payload, verifies the signature, checks
  id / timestamp / expiry / replay, and hands back the verified
  payload + manifest. the worker then does the work however it
  decides. customs, not management.
- job types are a closed set: `freeform` and `deploy-wordspace`.
  unknown types are rejected. the menu has two items and the kitchen
  does not improvise.

## layout

the cast, in order of appearance:

```
SPEC.md               settled architecture
README.md             this file
harness/harness.py    sign + verify, python3 stdlib only, openssl for ed25519
harness/worker.py     run a verified job, write the result atomically to spool/out/
bridge/bridge.py      vm-side bridge: hub api <-> spool (sse daemon + sync)
hooks/wake-spool.sh   hook poll script (live copy: ~/hooks/scripts/wake-spool.sh)
hooks/PROMPT.md       fixed worker instruction, registered with the hook
keys/publisher-public.pem   committed. the private key is NOT in git.
tests/                test scripts and fixtures
examples/             example event + manifest + payload
```

## install

```sh
git clone https://github.com/ozmos343/wake-trigger.git
cd wake-trigger

# spool + state dirs (live, not in the repo)
mkdir -p ~/hooks/spool/in ~/hooks/spool/out ~/hooks/spool/processing ~/hooks/spool/rejected
mkdir -p ~/hooks/state/wake-trigger
mkdir -p ~/hooks/scripts

# hook script
cp hooks/wake-spool.sh ~/hooks/scripts/wake-spool.sh
chmod +x ~/hooks/scripts/wake-spool.sh
```

the hook itself is registered by the main agent with the muse hooks
tools, poll interval 5 seconds (the runtime floor; the script blocks
inside each invocation waiting for work, see
`docs/push-transport-sketch.md` phase 0), prompt from
`hooks/PROMPT.md`. it is not registered from the shell. the shell
builds the doorbell; the agent hangs it.

keys: the private key lives at `keys/publisher-private.pem`, mode 600,
never committed. if you are setting this up fresh, generate a pair:

```sh
openssl genpkey -algorithm ED25519 -out keys/publisher-private.pem
chmod 600 keys/publisher-private.pem
openssl pkey -in keys/publisher-private.pem -pubout -out keys/publisher-public.pem
```

commit the public key, never the private key. one of these sentences
is a chore and the other is a lifestyle.

## trusted domain

the trusted domain is a user config var, not hardcoded, so a fork can
use its own domain. the default is `casuconsulto.click`.

priority, first match wins:

1. env var, for one run:
   `WAKE_TRUSTED_DOMAIN=example.com python3 harness/harness.py verify --event ...`
2. config file, permanent: `~/.config/wake-trigger/config.json` with
   `{"trusted_domain": "example.com"}`
3. default `casuconsulto.click` if neither is set.

the value is normalised: lowercase, scheme and path stripped, leading
and trailing dots stripped. `https://Example.COM./` becomes
`example.com`, having been relieved of its decorations. the host
check is host == domain or host ends with `.` + domain, and it runs
first in the harness, before any download. no point fetching a
payload just to find out it was never invited.

the examples in this repo use the default domain. if you change the
domain, point your payload urls at your own domain instead.

## worker deploy paths

the `deploy-wordspace` worker (`harness/worker.py`) runs a deploy
script against a deploy dir and reports the live site url. all three
are user config vars, same priority as the trusted domain — env var,
then `~/.config/wake-trigger/config.json`, then default:

| variable | config file key | default |
|---|---|---|
| `WAKE_DEPLOY_SCRIPT` | `deploy_script` | `~/workspace/etymology-explorer/build/deploy-wordspace.sh` |
| `WAKE_DEPLOY_DIR` | `deploy_dir` | `~/workspace/vercel-apps/wordspace` |
| `WAKE_SITE_URL` | `site_url` | `https://wordspace.casuconsulto.click` |

a fork points these at its own deploy script, site dir, and site url;
with nothing set the worker deploys wordspace exactly as it does
today, out of habit and configuration alike.

## publish a job

host the payload json somewhere on the configured trusted domain
(default `*.casuconsulto.click`) first. then:

```sh
# freeform, payload at https://test.casuconsulto.click/payload/<id>.json
python3 harness/harness.py sign \
  --type freeform \
  --manifest examples/freeform-manifest.json \
  --payload-url https://test.casuconsulto.click/payload/<id>.json \
  --private-key keys/publisher-private.pem
```

this writes a signed event to `~/hooks/spool/in/<id>.json`. the hook
picks it up within ~a second, the worker verifies it through the
harness, does the work, and writes the result to
`~/hooks/spool/out/<id>.json`. poll that file for your id. the reply
spool is the mailbox; there is no push notification, there is
checking the mailbox like it is 1997 and you are expecting something.

for local testing, serve the payload from a tiny local http server and
set `WAKE_CURL_RESOLVE=test.casuconsulto.click:80:127.0.0.1` so curl
maps the trusted hostname to localhost. see `tests/README.md`.

## verify a job by hand

```sh
python3 harness/harness.py verify \
  --event ~/hooks/spool/in/<id>.json \
  --public-key keys/publisher-public.pem
```

prints the verified `{"id", "type", "manifest", "payload",
"payload_url"}` on stdout, exits 0 on success, non-zero with a clear
error on any failure. the host check runs first and rejects before
any download, because the cheapest verification is the one that never
touches the network.

## run a verified job

```sh
python3 harness/harness.py verify --event ~/hooks/spool/processing/<id>.json \
  | python3 harness/worker.py
```

the worker runs the job for its type and writes the result atomically
to `~/hooks/spool/out/<id>.json`. add `--dry-run` to check a
deploy-wordspace job without deploying — all of the ceremony, none of
the consequences. this is what the hook worker runs after harness
verification.

## job types

- `freeform`: payload `{"message": "..."}`. the message is a freeform
  instruction from oz, not text to echo. the agent worker reads it,
  does what it says, and reports the outcome in the result. the script
  worker cannot run freeform jobs — it writes an error result instead,
  which is its way of saying it was not hired for this.
- `deploy-wordspace`: worker runs
  `~/workspace/etymology-explorer/build/deploy-wordspace.sh`
  (with the export path from the payload if given, otherwise no
  argument). the artifact export itself is still an agent step, there
  is no cli for it. the deploy script builds, deploys via vercel, and
  curl-verifies `https://wordspace.casuconsulto.click` live. note,
  with the air of a plaque on a historic building: this script
  pathway predates the deployment driver, through which deployments
  now go, and the worker has not been rewired to it yet.

## bridge (ec2 api to vm)

the spool lives on this vm and the bidipoqo api runs on the ec2 box,
mounted under /bidipoqo on the general-purpose api router
(`https://api.casuconsulto.click/bidipoqo`), so the web form's events
cannot land in `~/hooks/spool/in/` directly. geography is rude that
way. the bridge closes the gap: `bridge/bridge.py daemon` holds the
api's sse stream (`/api/bidipoqo/bridge/events`) and pulls on
`pending` frames, pushing results on spool change; the hook pass
supervises it (the bodge) and runs `bridge/bridge.py sync` as 30s
reconciliation behind it, claim-first so connector jobs never wait on
a sync round trip. push transport phase 1, dec 11, 2026; see
`docs/push-transport-sketch.md`. the api used to run on vercel
as hub serverless functions; it moved to the ec2 box dec 9, 2026,
because the hub hit vercel's hobby 12-function cap and oz decided
there was no need to use vercel for this. see `service/README.md`
for the service itself.

- token: `~/.config/bidipoqo/bridge.json`, mode 600,
  `{"token": "..."}` — written when the service was set up. missing
  or unreadable means a clean no-op, exit 0. no secrets in the script.
  a bridge with no token is just scenery, and it knows it.
- pull: `GET https://api.casuconsulto.click/bidipoqo/api/bidipoqo/pending`
  (`Authorization: Bearer <token>`) returns
  `{ok, events: [...]}`; each event is atomic-written to
  `~/hooks/spool/in/<id>.json`, then `POST /api/bidipoqo/claim {id}`.
- push: result files in `~/hooks/spool/out/` are `POST`ed to
  `/api/bidipoqo/result {id, result}` whenever their content hash
  changes (chain turns replace earlier turns server-side), enriched
  with chain/origin from the signed processing event. chain
  continuation starts are reported to `/api/bidipoqo/chain-turn` so
  status reads working, not stuck on the previous needs.
- lock: `~/hooks/state/wake-trigger/bridge.lock` (flock) — a sync
  already running means this one skips. two bridges at once is a
  traffic jam with extra steps.
- failure: always exits 0, never raises, ~10s total budget, errors to
  stderr only. the hook can never break because of the bridge. the
  bridge would rather quietly not exist than take the doorbell down
  with it.

test it: `python3 tests/test-bridge.py` drives it against a local
fake hub (26 checks: no-config no-op, wrong token, round trip, hash
re-post, chain enrichment, locked skip, daemon sse pull/push,
single-instance refusal, reconnect refetch, kill switches).

## chaining

chaining is a service feature (dec 11, 2026), not a per-consumer
convention: a worker turn that needs something it cannot do (send a
chat message, drive the live browser) returns `done: false` with a
`needs` block + `proof`; the main agent is woken, executes it with
its own tools, and submits a continuation turn; the worker verifies
the proof and finishes or needs again. a relay race where the baton
is a signed confession of inadequacy. every job is turn 1 of a
chain named by its id, linkage in the signed `manifest.chain`,
origin keying chains by consumer. consumers submit, poll `/status`
on the original id (`chain_state`: working / waiting-on-needs /
done / failed, plus answer/needs/proof/error), and act only on
done/failed. turn cap + deadline are service config (default 10 /
3600s, per-origin overrides, submit requests only tighten); expiry
fails the chain naming where it stalled, because a chain that dies
anonymously teaches nobody anything. the wake polls spool state
(`hooks/chain-scan.py`, deduped once per chain+turn), never trusting
completion handoffs. design record + consumer contract:
`docs/multiturn-tool-calling.md`.

## sharp edges

the part of the readme that is not joking, or is joking considerably
less:

- the harness does NOT sandbox the worker. it proves a message came
  from oz. a worker that wanted to go around it could. that is
  accepted, stated in the spec, not a bug to fix in v1.
- the payload content is NOT covered by the signature. the signature
  covers id, type, timestamp, expires_at, manifest, payload_url.
  payload content is trusted by virtue of living on a host oz
  controls. do not point payload_url at a host you do not control.
- the host check is a suffix check against the configured trusted
  domain (default `casuconsulto.click`): host is the domain or ends
  with `.` + domain. `casuconsulto.click.evil.com` does not pass
  under the default. change the domain with `WAKE_TRUSTED_DOMAIN`
  or `~/.config/wake-trigger/config.json`, see above.
- expired and replayed events are rejected. an id may only be used
  once, ever. seen ids live in
  `~/hooks/state/wake-trigger/seen-ids`.
- `manifest.origin` is a declared submitter label, self-reported and
  signed with the manifest. it exists so jobs can be attributed
  (which client sent this?) from the spool, result, and worker
  report. it is not proof of anything: anyone who can submit can
  claim any origin. absent origin reads as `unknown`. a name tag,
  not a passport.
- the private key is the whole trust root. if it leaks, anyone can
  sign valid-looking jobs. rotate it immediately (new pair, new
  public key committed) if you suspect a leak.
- the hook is the only thing that wakes tacitus. if the hook is
  disabled, jobs sit in `spool/in/` and nothing happens, forever,
  in perfect silence.
