#!/usr/bin/env bash
# Deploy the bidipoqo submission page to the EC2 box, where Caddy
# serves it at the root of bidipoqo.casuconsulto.click.
# Run from the VM. Source of truth is the taskitus repo
# (~/workspace/vercel-apps/projects-hub, branch demo-remote-control):
# bidipoqo/index.html + the hub assets it references. The box copy
# differs from the hub copy in exactly two places, patched here:
#   - backlink "../" -> "https://casuconsulto.click/" (on the subdomain
#     there is no parent page; "../" would link to the page itself)
#   - og:url -> https://bidipoqo.casuconsulto.click/
# The API base is the same in both copies
# (https://api.casuconsulto.click/bidipoqo/api/bidipoqo).
# The hub page at casuconsulto.click/bidipoqo/ is deployed with the
# hub (deploy-hub.sh) and is not touched by this script.
set -euo pipefail

BOX=ubuntu@casuconsulto.click
KEY=/home/hatch/.ssh/bouncer-aws.pem
REMOTE=/home/ubuntu/bidipoqo-page
HUB="$HOME/workspace/vercel-apps/projects-hub"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/assets/shared/css" "$STAGE/assets/shared/js"
cp "$HUB/bidipoqo/index.html" "$STAGE/index.html"
cp "$HUB/assets/shared/css/living-background.css" "$STAGE/assets/shared/css/"
cp "$HUB/assets/site.css" "$STAGE/assets/"
cp "$HUB/assets/shared/js/glyph-field.js" "$STAGE/assets/shared/js/"
cp "$HUB/assets/shared/js/living-background.js" "$STAGE/assets/shared/js/"
cp "$HUB/assets/shared/js/theme-toggle.js" "$STAGE/assets/shared/js/"
cp "$HUB/assets/apple-touch-icon.png" "$STAGE/assets/"

# subdomain patches (see header): backlink + og:url.
sed -i 's|href="\.\./"|href="https://casuconsulto.click/"|' "$STAGE/index.html"
sed -i 's|content="https://casuconsulto.click/bidipoqo/"|content="https://bidipoqo.casuconsulto.click/"|' "$STAGE/index.html"

# caddy runs as its own user, not ubuntu: the files must be
# world-readable or the subdomain answers 403 (the staging dir
# comes from mktemp, mode 700, and repo files are 660).
chmod -R a+rX "$STAGE"

echo "== rsync page to the box =="
rsync -az --delete -e "ssh -i $KEY -o StrictHostKeyChecking=accept-new" \
  "$STAGE"/ "$BOX:$REMOTE"/

echo "== verify =="
curl -s "https://bidipoqo.casuconsulto.click/" -o /tmp/bidipoqo-page.html -w "root: %{http_code}\n"
grep -q "api.casuconsulto.click/bidipoqo/api/bidipoqo" /tmp/bidipoqo-page.html \
  && echo "page serves with the new api base" \
  || { echo "page is missing the new api base"; exit 1; }
grep -q "what should it do?" /tmp/bidipoqo-page.html \
  && echo "form present" \
  || { echo "form missing from the served page"; exit 1; }
if grep -q ":8003" /tmp/bidipoqo-page.html; then
  echo "page still references :8003"; exit 1
else
  echo "no :8003 refs in the served page"
fi
echo "page deploy done: https://bidipoqo.casuconsulto.click/"
