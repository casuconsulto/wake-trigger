# wake-trigger

a signed doorbell for an ai agent: scripts and web pages can trigger
work in Muse (the ai agent runtime oz uses; the agent's name is
tacitus) without holding any credentials to the agent itself. a
publisher signs an event with an ed25519 key, the event points at a
payload hosted on a trusted domain, a hook watching a spool directory
wakes the agent, the agent verifies the event, does the work, and
writes the result back to a reply spool.

design: [SPEC.md](SPEC.md). history: [docs/history.md](docs/history.md).

## how it works

- the queue is a local spool directory (`~/hooks/spool/in/`), polled
  by a hook every 5 seconds. no broker.
- events are signed with ed25519, not encrypted: what matters is
  proof the event came from the key holder, not secrecy.
- the harness is a verifier/extractor, not a tool gate. it checks the
  payload host against the trusted domain first (before any
  download), downloads the payload, verifies the signature, checks
  id / timestamp / expiry / replay, and hands back the verified
  payload + manifest. the worker then does the work however it
  decides.
- job types are a closed set: `freeform` and `deploy-wordspace`.
  unknown types are rejected.
- results land atomically in `~/hooks/spool/out/<id>.json`; poll that
  file for your job id.
- a job can chain: if a worker turn needs something it cannot do
  itself (send a chat message, drive a browser), it returns
  `done: false` with a `needs` block, the main agent executes that
  part, and a continuation turn finishes the job. consumers poll
  status on the original id and act only on done/failed. see
  `docs/multiturn-tool-calling.md`.

## structure

```
SPEC.md                    settled architecture
harness/harness.py         sign + verify (python3 stdlib, openssl for ed25519)
harness/worker.py          run a verified job, write the result to spool/out/
bridge/bridge.py           vm-side bridge between the web api and the spool
service/                   the web api + submission page backend (bidipoqo)
hooks/wake-spool.sh        hook poll script
hooks/PROMPT.md            fixed worker instruction registered with the hook
hooks/chain-scan.py        chain-state scanner for the wake hook
connector/                 connector declaration for submitting jobs
keys/publisher-public.pem  committed public key; the private key is NOT in git
examples/                  example events, manifests, payloads
tests/                     test scripts (see tests/README.md)
docs/                      design notes (chaining, push transport, boundaries)
```

## install

```sh
git clone https://github.com/casuconsulto/wake-trigger.git
cd wake-trigger

mkdir -p ~/hooks/spool/in ~/hooks/spool/out ~/hooks/spool/processing ~/hooks/spool/rejected
mkdir -p ~/hooks/state/wake-trigger
mkdir -p ~/hooks/scripts
cp hooks/wake-spool.sh ~/hooks/scripts/wake-spool.sh
chmod +x ~/hooks/scripts/wake-spool.sh
```

the hook itself is registered by the main agent with the muse hooks
tools (poll interval 5 seconds, prompt from `hooks/PROMPT.md`); it is
not registered from the shell.

keys: the private key lives at `keys/publisher-private.pem`, mode
600, never committed. setting up fresh, generate a pair:

```sh
openssl genpkey -algorithm ED25519 -out keys/publisher-private.pem
chmod 600 keys/publisher-private.pem
openssl pkey -in keys/publisher-private.pem -pubout -out keys/publisher-public.pem
```

commit the public key, never the private key.

## trusted domain

payloads must be hosted on a configured trusted domain (default
`casuconsulto.click`, oz's domain; subdomains count). a fork sets its
own, first match wins:

1. env var, for one run: `WAKE_TRUSTED_DOMAIN=example.com`
2. config file `~/.config/wake-trigger/config.json`:
   `{"trusted_domain": "example.com"}`
3. the default

the value is normalised (lowercase, scheme/path/dots stripped). the
host check is host == domain or host ends with `.` + domain, and it
runs before any download.

## publish a job

host the payload json somewhere on the trusted domain first, then:

```sh
python3 harness/harness.py sign \
  --type freeform \
  --manifest examples/freeform-manifest.json \
  --payload-url https://test.casuconsulto.click/payload/<id>.json \
  --private-key keys/publisher-private.pem
```

this writes a signed event to `~/hooks/spool/in/<id>.json`. the hook
picks it up, the worker verifies it through the harness, does the
work, and writes the result to `~/hooks/spool/out/<id>.json`.

for local testing, serve the payload from a tiny local http server
and set `WAKE_CURL_RESOLVE=test.casuconsulto.click:80:127.0.0.1` so
curl maps the trusted hostname to localhost. see `tests/README.md`.

## verify / run by hand

```sh
python3 harness/harness.py verify \
  --event ~/hooks/spool/in/<id>.json \
  --public-key keys/publisher-public.pem
# prints {"id", "type", "manifest", "payload", "payload_url"}, exit 0 on success

python3 harness/harness.py verify --event ~/hooks/spool/processing/<id>.json \
  | python3 harness/worker.py
# runs the job, writes the result atomically to spool/out/;
# --dry-run checks a deploy-wordspace job without deploying
```

## job types

- `freeform` — payload `{"message": "..."}`: a freeform instruction
  for the agent worker, which reads it, does what it says, and
  reports the outcome. the script worker cannot run freeform jobs;
  it writes an error result instead.
- `deploy-wordspace` — runs a configured deploy script for one of
  oz's sites and reports the live url. the script, deploy directory,
  and site url are config vars (env var, then
  `~/.config/wake-trigger/config.json`, then oz's defaults):
  `WAKE_DEPLOY_SCRIPT`, `WAKE_DEPLOY_DIR`, `WAKE_SITE_URL`. a fork
  points these at its own deploy.

## web submission (bidipoqo) and the bridge

there is also a web front door: a submission page where oz (passcode
or passkey sign-in) or a programmatic dispatcher (bearer token) can
submit a freeform job; the api in `service/` signs the event and
queues it. the api runs on a server while the spool lives on the
agent's vm, so `bridge/bridge.py` closes the gap: its daemon holds
the api's event stream and pulls pending jobs into the spool, pushes
results back as they appear, and a periodic sync reconciles. the
bridge needs a token file (`~/.config/bidipoqo/bridge.json`, mode
600); missing or unreadable means a clean no-op. it always exits 0
and never raises — the hook can never break because of the bridge.
see `service/README.md` for the api itself.

## tests

```sh
python3 tests/test-harness.py   # signing, verification, hook supervisor
python3 tests/test-bridge.py    # bridge against a local fake api
python3 tests/test-service.py   # web api auth + chaining
```

`tests/README.md` lists the rest (connector, chain-scan, reconcile,
passkey).

## sharp edges

- the harness does **not** sandbox the worker. it proves a message
  came from the key holder; a worker that wanted to go around it
  could. accepted and stated in the spec.
- the payload content is **not** covered by the signature (the
  signature covers id, type, timestamp, expires_at, manifest,
  payload_url). payload content is trusted by virtue of living on a
  host the owner controls. do not point payload_url at a host you do
  not control.
- expired and replayed events are rejected; an id may only be used
  once, ever. seen ids live in `~/hooks/state/wake-trigger/seen-ids`.
- `manifest.origin` is a declared submitter label, self-reported and
  signed with the manifest. it attributes jobs to a client; it is not
  proof of anything. absent origin reads as `unknown`.
- the private key is the whole trust root. if it leaks, anyone can
  sign valid-looking jobs — rotate it immediately (new pair, new
  public key committed).
- the hook is the only thing that wakes the agent. if the hook is
  disabled, jobs sit in `spool/in/` and nothing happens.
