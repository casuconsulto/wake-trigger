#!/usr/bin/env bash
# deploy the bidipoqo api to the ec2 box (mounted under /bidipoqo on
# api.casuconsulto.click:443, caddy strips the prefix -> 127.0.0.1:8004).
# run from the vm. javascript (bun) since the 2026-12-31 port;
# python app.py/passkey.py + venv stay on the box as rollback
# (bidipoqo.service.pre-js-port), never deleted by this script.
# --stage: code only, no restart.
#
# steps: rsync js + unit (+ python rollback files) -> ensure passkey
# registry dir + publisher key (scp only if missing) -> .env only if
# absent on the box (built from operator env + bridge.json, never
# printed; an existing .env is never clobbered) -> memory cap drop-in
# sized for bun -> systemd install/restart -> smoke /bidipoqo/health.
# does not touch caddy (blocks already live), dns, or other services.
set -euo pipefail

BOX=ubuntu@casuconsulto.click
KEY=/home/hatch/.ssh/bouncer-aws.pem
REMOTE=/home/ubuntu/bidipoqo
HERE="$(cd "$(dirname "$0")" && pwd)"
STAGE=0
[ "${1:-}" = "--stage" ] && STAGE=1
SSH="ssh -i $KEY -o StrictHostKeyChecking=accept-new"

echo "== rsync code =="
rsync -az \
  -e "$SSH" \
  "$HERE"/app.mjs "$HERE"/passkey.mjs \
  "$HERE"/app.py "$HERE"/passkey.py "$HERE"/requirements.txt \
  "$HERE"/bidipoqo.service "$HERE"/bidipoqo.service.pre-js-port \
  "$BOX:$REMOTE"/

echo "== remote setup: passkey dir, bun =="
$SSH "$BOX" bash -s <<'REMOTE_EOF'
set -euo pipefail
mkdir -p /home/ubuntu/passkeys
chmod 700 /home/ubuntu/passkeys
/home/ubuntu/.bun/bin/bun --version
REMOTE_EOF

echo "== publisher key (scp, only if missing on the box) =="
if $SSH "$BOX" "test -f $REMOTE/publisher-private.pem"; then
  echo "key already on the box, leaving it alone"
else
  scp -i "$KEY" -o StrictHostKeyChecking=accept-new \
    "$HOME/workspace/wake-trigger/keys/publisher-private.pem" \
    "$BOX:$REMOTE/publisher-private.pem"
  $SSH "$BOX" "chmod 600 $REMOTE/publisher-private.pem"
  echo "key transferred, mode 600"
fi

if [ "$STAGE" = "1" ]; then
  echo "== staged: code on the box, service NOT restarted =="
  exit 0
fi

echo "== .env (only if absent; existing .env never clobbered) =="
if $SSH "$BOX" "test -f $REMOTE/.env"; then
  echo ".env already on the box, leaving it alone"
else
  TMPENV="$(mktemp)"
  trap 'rm -f "$TMPENV"' EXIT
  python3 - "$REMOTE" > "$TMPENV" <<'PYEOF'
import json, os, sys
remote = sys.argv[1]
bridge = json.load(open(os.path.expanduser("~/.config/bidipoqo/bridge.json")))["token"]
lines = [
    "# bidipoqo api secrets — mode 600, never in git. written by deploy.sh.",
    "BIDIPOQO_BRIDGE_TOKEN=" + bridge,
    "BIDIPOQO_PUBLISHER_PRIVATE_KEY=%s/publisher-private.pem" % remote,
    "BIDIPOQO_PUBLIC_BASE=https://api.casuconsulto.click/bidipoqo",
    "PASSKEY_STATE=/home/ubuntu/passkeys/passkeys.json",
]
for name in ("BIDIPOQO_UI_PASSCODE_HASH", "BIDIPOQO_UI_SECRET"):
    value = os.environ.get(name, "")
    if not value:
        print("missing required secret in environment: %s" % name, file=sys.stderr)
        sys.exit(1)
    lines.append("%s=%s" % (name, value))
if os.environ.get("BIDIPOQO_SUBMIT_TOKEN"):
    lines.append("BIDIPOQO_SUBMIT_TOKEN=" + os.environ["BIDIPOQO_SUBMIT_TOKEN"])
print("\n".join(lines))
PYEOF
  scp -i "$KEY" -o StrictHostKeyChecking=accept-new "$TMPENV" "$BOX:$REMOTE/.env"
  $SSH "$BOX" "chmod 600 $REMOTE/.env"
  echo ".env written, mode 600"
fi

echo "== systemd + bun memory cap drop-in =="
# python-era cap was MemoryHigh=15M/Max=80M; bun resident floor is
# higher (other ported bun services run 48-64M high). rollback:
# restore 15M/80M values + pre-js unit together.
$SSH "$BOX" bash -s <<'REMOTE_EOF'
set -euo pipefail
sudo mkdir -p /etc/systemd/system/bidipoqo.service.d
sudo tee /etc/systemd/system/bidipoqo.service.d/10-one-box-cap.conf >/dev/null <<'EOF'
# one-box cap, bun sizing (2026-12-31 js port; python-era 15M/80M).
# rollback with bidipoqo.service.pre-js-port: restore 15M/80M/48M.
[Service]
MemoryHigh=48M
MemoryMax=128M
MemorySwapMax=48M
EOF
sudo cp /home/ubuntu/bidipoqo/bidipoqo.service /etc/systemd/system/bidipoqo.service
sudo systemctl daemon-reload
sudo systemctl enable bidipoqo.service >/dev/null
sudo systemctl restart bidipoqo.service
sleep 2
sudo systemctl status bidipoqo.service --no-pager | head -8
REMOTE_EOF

echo "== smoke test =="
curl -s https://api.casuconsulto.click/bidipoqo/health; echo
echo "deploy done: https://api.casuconsulto.click/bidipoqo/health"
