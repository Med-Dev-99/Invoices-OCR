#!/usr/bin/env bash
# Installs (or updates) the server side of the deployment. Run from a machine with root SSH access
# to the server; it is idempotent.
#
#   DEPLOY_HOST=root@<server> deploy/server/setup.sh --ci-key ~/.ssh/ocr-invoices-ci.pub   # first time
#   DEPLOY_HOST=root@<server> deploy/server/setup.sh          # after changing compose or monitoring
#
# On the server it installs:
#   /usr/local/sbin/ocr-invoices-gateway          root-owned deploy gateway (the only thing CI can run)
#   /opt/ocr-invoices/docker-compose.yml          the stack: app, model server, Prometheus, Grafana
#   /opt/ocr-invoices/monitoring/                 Prometheus config, alert rules, Grafana dashboards
#   user ocr-invoices-deploy                      no password, no shell access: its key is forced to the gateway
#   /etc/sudoers.d/ocr-invoices-cd                one NOPASSWD rule: the gateway, without arguments
#   /etc/ssh/sshd_config.d/10-ocr-invoices.conf   AllowUsers ocr-invoices-deploy (validated before reload)
#
# /opt/ocr-invoices/.env (settings and the Grafana password, from .env.example) must exist already;
# it is never overwritten. App images are not installed here: CI ships them through the gateway.
set -euo pipefail

HOST="${DEPLOY_HOST:?set DEPLOY_HOST, for example root@203.0.113.10}"
CI_KEY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --ci-key) CI_KEY="${2:?--ci-key needs a public key file}"; shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
if [ -n "$CI_KEY" ] && ! grep -qE '^ssh-ed25519 [A-Za-z0-9+/=]+( .*)?$' "$CI_KEY"; then
  echo "$CI_KEY is not an ed25519 public key" >&2; exit 2
fi

cd "$(dirname "$0")/../.."
STAGE="$(ssh -o BatchMode=yes "$HOST" 'mktemp -d /tmp/ocr-invoices-setup.XXXXXX')"
trap 'ssh -o BatchMode=yes "$HOST" "rm -rf $STAGE" >/dev/null 2>&1 || true' EXIT

echo "▸ uploading server files"
scp -q -o BatchMode=yes deploy/server/ocr-invoices-gateway docker-compose.yml "$HOST:$STAGE/"
scp -q -r -o BatchMode=yes monitoring "$HOST:$STAGE/monitoring"
if [ -n "$CI_KEY" ]; then scp -q -o BatchMode=yes "$CI_KEY" "$HOST:$STAGE/ci.pub"; fi

echo "▸ installing on $HOST"
ssh -o BatchMode=yes "$HOST" bash -s -- "$STAGE" <<'REMOTE'
set -euo pipefail
STAGE="$1"
ROOT=/opt/ocr-invoices
COMPOSE=(docker compose -p ocr-invoices -f "$ROOT/docker-compose.yml" --project-directory "$ROOT")

[ -f "$ROOT/.env" ] || { echo "  ✗ $ROOT/.env is missing: copy .env.example there and set the Grafana password" >&2; exit 1; }

python3 -m py_compile "$STAGE/ocr-invoices-gateway"
install -o root -g root -m 0755 "$STAGE/ocr-invoices-gateway" /usr/local/sbin/ocr-invoices-gateway
install -d -o root -g root -m 0755 "$ROOT" "$ROOT/monitoring"
install -d -o root -g root -m 0700 "$ROOT/logs"
echo "  ✓ gateway"

# Monitoring files are bind-mounted one by one, so they are rewritten in place (cp keeps the inode).
sums() { (cd "$ROOT" && find monitoring -type f -exec sha256sum {} + | sort); }
before="$(sums)"
cp -R "$STAGE/monitoring/." "$ROOT/monitoring/"
chown -R root:root "$ROOT/monitoring" && chmod -R u=rwX,go=rX "$ROOT/monitoring"
install -o root -g root -m 0644 "$STAGE/docker-compose.yml" "$ROOT/docker-compose.yml"
"${COMPOSE[@]}" config --quiet
echo "  ✓ compose file and monitoring config"

# A server deployed by hand before CI ran the image tagged :latest; keep it as the active one.
if ! docker image inspect ocr-invoices-app:current >/dev/null 2>&1 \
   && docker image inspect ocr-invoices-app:latest >/dev/null 2>&1; then
  docker tag ocr-invoices-app:latest ocr-invoices-app:current
  echo "  ✓ the hand-built image is now ocr-invoices-app:current"
fi
if docker image inspect ocr-invoices-app:current >/dev/null 2>&1; then
  "${COMPOSE[@]}" up -d --no-build --remove-orphans
else
  "${COMPOSE[@]}" up -d --no-build --remove-orphans ollama prometheus grafana node-exporter
  echo "  • no app image yet: the first CI deploy starts the app"
fi
if [ "$before" != "$(sums)" ]; then
  "${COMPOSE[@]}" restart prometheus grafana >/dev/null
  echo "  ✓ Prometheus and Grafana restarted with the new config"
fi

if ! id ocr-invoices-deploy >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/ocr-invoices-deploy --shell /bin/sh \
    --comment 'CI deploys of Invoices OCR' ocr-invoices-deploy
fi
passwd -l ocr-invoices-deploy >/dev/null
echo "  ✓ user ocr-invoices-deploy (password locked)"

if [ -f "$STAGE/ci.pub" ]; then
  install -d -o ocr-invoices-deploy -g ocr-invoices-deploy -m 0700 /var/lib/ocr-invoices-deploy/.ssh
  printf 'restrict,command="/usr/bin/sudo -n /usr/local/sbin/ocr-invoices-gateway" %s\n' "$(head -1 "$STAGE/ci.pub")" > "$STAGE/authorized_keys"
  install -o ocr-invoices-deploy -g ocr-invoices-deploy -m 0600 "$STAGE/authorized_keys" /var/lib/ocr-invoices-deploy/.ssh/authorized_keys
  echo "  ✓ CI key authorised (forced to the gateway, no tty, no forwarding)"
fi

printf '%s\n' \
  'Defaults:ocr-invoices-deploy env_keep += "SSH_ORIGINAL_COMMAND"' \
  'ocr-invoices-deploy ALL=(root) NOPASSWD: /usr/local/sbin/ocr-invoices-gateway ""' > "$STAGE/sudoers"
visudo -cqf "$STAGE/sudoers"
install -o root -g root -m 0440 "$STAGE/sudoers" /etc/sudoers.d/ocr-invoices-cd
echo "  ✓ sudo rule"

# Add ocr-invoices-deploy to the users sshd accepts without touching the other drop-ins.
# AllowUsers lines accumulate; this is verified before sshd is reloaded, and reverted otherwise.
DROPIN=/etc/ssh/sshd_config.d/10-ocr-invoices.conf
if ! sshd -T 2>/dev/null | grep -qx 'allowusers ocr-invoices-deploy'; then
  before="$(sshd -T | grep -c '^allowusers ' || true)"
  printf '%s\n' '# Invoices OCR CI deploys: the key is forced to /usr/local/sbin/ocr-invoices-gateway' 'AllowUsers ocr-invoices-deploy' > "$DROPIN"
  chmod 0644 "$DROPIN"
  after="$(sshd -T 2>/dev/null | grep -c '^allowusers ' || true)"
  if ! sshd -t || [ "$after" -ne $((before + 1)) ] || ! sshd -T | grep -qx 'allowusers root'; then
    rm -f "$DROPIN"; echo "  ✗ sshd validation failed; change reverted" >&2; exit 1
  fi
  systemctl reload ssh
fi
echo "  ✓ sshd accepts ocr-invoices-deploy (key only)"

echo "  current deployment: $(SSH_ORIGINAL_COMMAND=status /usr/local/sbin/ocr-invoices-gateway | tr -d '\n' | cut -c1-200)"
REMOTE

echo "✓ server ready"
if [ -n "$CI_KEY" ]; then
  echo "  known_hosts line for the DEPLOY_KNOWN_HOSTS secret:"
  ssh-keyscan -t ed25519 "${HOST#*@}" 2>/dev/null
fi
exit 0
