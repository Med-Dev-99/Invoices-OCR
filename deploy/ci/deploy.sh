#!/usr/bin/env bash
# Ships a tested image archive to the server through the deploy gateway, activates it and checks
# that the app runs the new revision.
#
#   deploy/ci/deploy.sh <image.tar.gz> <revision>
#
# In CI:   DEPLOY_HOST=ocr-invoices-deploy@<server>, DEPLOY_SSH_KEY and DEPLOY_KNOWN_HOSTS are set;
#          the key can only run the gateway, which receives the arguments as SSH_ORIGINAL_COMMAND.
# By hand: DEPLOY_HOST=root@<server> with your own SSH access calls the same gateway.
set -euo pipefail

ARCHIVE="${1:?usage: deploy.sh <image.tar.gz> <revision>}"
REVISION="${2:?usage: deploy.sh <image.tar.gz> <revision>}"
HOST="${DEPLOY_HOST:?DEPLOY_HOST is not set}"
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=15)

if [ -n "${DEPLOY_SSH_KEY:-}" ]; then
  keys="$(mktemp -d)"; trap 'rm -rf "$keys"' EXIT
  printf '%s\n' "$DEPLOY_SSH_KEY" > "$keys/id"; chmod 600 "$keys/id"
  printf '%s\n' "${DEPLOY_KNOWN_HOSTS:?DEPLOY_KNOWN_HOSTS is not set}" > "$keys/known_hosts"
  SSH+=(-i "$keys/id" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$keys/known_hosts")
  gateway() { "${SSH[@]}" "$HOST" "$*"; }
else
  gateway() { "${SSH[@]}" "$HOST" "SSH_ORIGINAL_COMMAND='$*' /usr/local/sbin/ocr-invoices-gateway"; }
fi

sum="$(sha256sum "$ARCHIVE" | cut -d' ' -f1)"
echo "▸ uploading image $REVISION ($(du -h "$ARCHIVE" | cut -f1))"
gateway image "$REVISION" "$sum" < "$ARCHIVE"

echo "▸ activating (the app restarts; its queue resumes by itself)"
gateway activate "$REVISION" </dev/null

echo "▸ verifying"
running="$(gateway status </dev/null | python3 -c 'import json, sys; print(json.load(sys.stdin).get("running_revision") or "")')"
if [ "$running" != "$REVISION" ]; then
  echo "✗ the server runs '${running:-nothing}', expected $REVISION" >&2; exit 1
fi
echo "✓ the server runs $REVISION"
