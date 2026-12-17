#!/usr/bin/env bash
# Deploy the bidipoqo api to the EC2 box (mounted under /bidipoqo on
# api.casuconsulto.click:443, the general-purpose api router).
# Run from the VM. Full go-live; for a code-only refresh without the
# secrets present, use ./deploy.sh --stage (rsync + venv + unit install,
# no start, no caddy/sg changes).
#
# Steps: rsync code -> venv + pip deps -> publisher key (scp, only if
# not already on the box) -> .env (secrets are read from the VM, never
# printed) -> systemd install/enable/restart -> caddy: /bidipoqo path
# in the api.casuconsulto.click block + file-server block for
# bidipoqo.casuconsulto.click -> smoke test /bidipoqo/health. (443 is already
# open in the security group — the gigglebitch api serves on it — so
# no sg change is needed.)
# Does NOT touch kinesys (:8001/:8002), gigglebitch api (:8000),
# Caddy's other blocks, or DNS.
set -euo pipefail

BOX=ubuntu@54.204.96.124
KEY=/home/hatch/.ssh/bouncer-aws.pem
REMOTE=/home/ubuntu/bidipoqo
SG=sg-06f9d6775c316b7a8
AWSCLI=/home/hatch/workspace/venvs/awscli/bin/aws
HERE="$(cd "$(dirname "$0")" && pwd)"
STAGE=0
[ "${1:-}" = "--stage" ] && STAGE=1

echo "== rsync code =="
rsync -az --delete \
  --exclude data/ --exclude __pycache__/ --exclude .git/ --exclude deploy.sh \
  -e "ssh -i $KEY -o StrictHostKeyChecking=accept-new" \
  "$HERE"/app.py "$HERE"/passkey.py "$HERE"/requirements.txt \
  "$HERE"/bidipoqo.service \
  "$BOX:$REMOTE"/

echo "== remote setup: venv + deps =="
ssh -i "$KEY" "$BOX" bash -s <<'REMOTE_EOF'
set -euo pipefail
cd /home/ubuntu/bidipoqo
if [ ! -x venv/bin/python ]; then python3 -m venv venv; fi
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt
openssl version
# shared passkey registry dir (dec 17, 2026): PASSKEY_STATE in the
# .env points at /home/ubuntu/passkeys/passkeys.json, shared with
# the other passkey surfaces on this box and partitioned by rp_id.
# ensure the dir exists (mode 700; the registry file itself is
# created mode 600 by passkey.py). never touched beyond this —
# existing enrollments in it are not ours to rewrite.
mkdir -p /home/ubuntu/passkeys
chmod 700 /home/ubuntu/passkeys
REMOTE_EOF

echo "== publisher key (scp, only if missing on the box) =="
if ssh -i "$KEY" "$BOX" "test -f $REMOTE/publisher-private.pem"; then
  echo "key already on the box, leaving it alone"
else
  scp -i "$KEY" -o StrictHostKeyChecking=accept-new \
    "$HOME/workspace/wake-trigger/keys/publisher-private.pem" \
    "$BOX:$REMOTE/publisher-private.pem"
  ssh -i "$KEY" "$BOX" "chmod 600 $REMOTE/publisher-private.pem"
  echo "key transferred, mode 600"
fi

if [ "$STAGE" = "1" ]; then
  echo "== staged: code + venv + key on the box, service NOT started =="
  echo "run ./deploy.sh (no --stage) once the .env secrets are in place."
  exit 0
fi

echo "== .env (values read from the vm, never printed) =="
# build the file locally first: if a required secret is missing the
# python exits non-zero and set -e aborts BEFORE anything is copied,
# so a good .env on the box is never clobbered by an empty file.
# preserve an existing machine-submit token across .env rebuilds
# (Dec 10, 2026): the token lives only on the box; a rebuild that
# dropped it would break tasks dispatch silently. fetched here, never
# printed, passed to the python below as an env var.
EXISTING_SUBMIT_TOKEN="$(ssh -i "$KEY" "$BOX" "grep -h '^BIDIPOQO_SUBMIT_TOKEN=' $REMOTE/.env 2>/dev/null | cut -d= -f2- || true")"
TMPENV="$(mktemp)"
BIDIPOQO_SUBMIT_TOKEN="$EXISTING_SUBMIT_TOKEN" python3 - "$REMOTE" > "$TMPENV" <<'PYEOF'
import json, os, sys
remote = sys.argv[1]
bridge = json.load(open(os.path.expanduser("~/.config/bidipoqo/bridge.json")))["token"]
lines = [
    "# bidipoqo api secrets — mode 600, never in git. written by deploy.sh.",
    "BIDIPOQO_BRIDGE_TOKEN=%s" % bridge,
    "BIDIPOQO_PUBLISHER_PRIVATE_KEY=%s/publisher-private.pem" % remote,
    "BIDIPOQO_PUBLIC_BASE=https://api.casuconsulto.click/bidipoqo",
    # shared ec2 passkey registry (dec 17, 2026), partitioned by
    # rp_id; dir ensured in the remote-setup step above.
    "PASSKEY_STATE=/home/ubuntu/passkeys/passkeys.json",
]
# passcode hash + ui secret come from the vercel project env; they are
# supplied by the operator (as env vars to this script), never generated
# here. if either is missing, fail loudly instead of writing a broken .env.
for name in ("BIDIPOQO_UI_PASSCODE_HASH", "BIDIPOQO_UI_SECRET"):
    value = os.environ.get(name, "")
    if not value:
        print("missing required secret in environment: %s" % name, file=sys.stderr)
        sys.exit(1)
    lines.append("%s=%s" % (name, value))
submit_token = os.environ.get("BIDIPOQO_SUBMIT_TOKEN", "")
if submit_token:
    lines.append("BIDIPOQO_SUBMIT_TOKEN=%s" % submit_token)
print("\n".join(lines))
PYEOF
scp -i "$KEY" -o StrictHostKeyChecking=accept-new "$TMPENV" "$BOX:$REMOTE/.env"
ssh -i "$KEY" "$BOX" "chmod 600 $REMOTE/.env"
rm -f "$TMPENV"
echo ".env written, mode 600"

echo "== systemd =="
ssh -i "$KEY" "$BOX" bash -s <<'REMOTE_EOF'
set -euo pipefail
sudo cp /home/ubuntu/bidipoqo/bidipoqo.service /etc/systemd/system/bidipoqo.service
sudo systemctl daemon-reload
sudo systemctl enable bidipoqo.service >/dev/null
sudo systemctl restart bidipoqo.service
sleep 3
sudo systemctl status bidipoqo.service --no-pager | head -8
REMOTE_EOF

echo "== caddy: /bidipoqo on api.casuconsulto.click + page on bidipoqo.casuconsulto.click =="
ssh -i "$KEY" "$BOX" bash -s <<'REMOTE_EOF'
set -euo pipefail
sudo python3 - <<'PYEOF'
import re
path = "/etc/caddy/Caddyfile"
text = open(path).read()
orig = text
# 1. /bidipoqo path in the api router block (strip prefix -> :8004).
if "handle_path /bidipoqo*" not in text:
    text = text.replace(
        "api.casuconsulto.click {\n\treverse_proxy 127.0.0.1:8000\n}",
        "api.casuconsulto.click {\n\t# bidipoqo is mounted under /bidipoqo on the general-purpose\n\t# api router (Dec 9, 2026): strip the prefix and proxy to the\n\t# bidipoqo backend on :8004. everything else still goes to\n\t# the gigglebitch api on :8000.\n\thandle_path /bidipoqo* {\n\t\treverse_proxy 127.0.0.1:8004\n\t}\n\n\treverse_proxy 127.0.0.1:8000\n}",
        1)
# 2. subdomain serves the static submission page, not the api.
if "bidipoqo-page" not in text:
    text = re.sub(
        r"bidipoqo\.casuconsulto\.click \{\n\treverse_proxy 127\.0\.0\.1:8004\n\}",
        "bidipoqo.casuconsulto.click {\n\t# the submission page (Dec 9, 2026) — static files in\n\t# /home/ubuntu/bidipoqo-page. the api lives under /bidipoqo\n\t# on api.casuconsulto.click.\n\troot * /home/ubuntu/bidipoqo-page\n\tfile_server\n}",
        text, count=1)
if text != orig:
    open(path, "w").write(text)
    print("caddyfile updated")
else:
    print("caddyfile already in the new shape")
PYEOF
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
echo "caddy validated + reloaded"
REMOTE_EOF

echo "== smoke test =="
curl -s https://api.casuconsulto.click/bidipoqo/health; echo
echo "deploy done: https://api.casuconsulto.click/bidipoqo/health"
