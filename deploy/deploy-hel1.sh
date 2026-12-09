#!/usr/bin/env bash
# Deploy / update eu-einvoice-validator on hel1. Run from a workstation with `ssh hel1` configured.
# Idempotent: re-running rebuilds the image and restarts the container. Does not print secrets.
set -euo pipefail

HOST="${HOST:-hel1}"
REMOTE_DIR="${REMOTE_DIR:-/opt/eu-einvoice-validator}"
CADDYFILE="${CADDYFILE:-/opt/deckme/deploy/Caddyfile}"
CADDY_CONTAINER="${CADDY_CONTAINER:-deploy-caddy-1}"
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Sync source to $HOST:$REMOTE_DIR"
ssh "$HOST" "mkdir -p '$REMOTE_DIR/data'"
rsync -az --delete \
  --exclude .git --exclude .venv --exclude data --exclude .env --exclude '__pycache__' --exclude .pytest_cache \
  "$SRC_DIR/" "$HOST:$REMOTE_DIR/"

echo "==> Ensure .env (IP_HASH_SALT generated on first deploy) and data dir ownership"
ssh "$HOST" "set -e; cd '$REMOTE_DIR'
  if [ ! -f .env ]; then
    umask 077
    sed \"s|^IP_HASH_SALT=.*|IP_HASH_SALT=\$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')|; s|^TRUST_PROXY_HEADERS=.*|TRUST_PROXY_HEADERS=true|\" .env.example > .env
  fi
  chown -R 10001:10001 data"

echo "==> Build and start container"
ssh "$HOST" "cd '$REMOTE_DIR' && docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"

echo "==> Wait for container health"
ssh "$HOST" 'for i in $(seq 1 30); do s=$(docker inspect -f "{{.State.Health.Status}}" eu-einvoice-validator 2>/dev/null || echo none); [ "$s" = healthy ] && { echo healthy; exit 0; }; sleep 2; done; echo "not healthy: $s"; exit 1'
ssh "$HOST" 'curl -fsS http://127.0.0.1:3310/healthz'

echo "==> Install Caddy site block (only if missing), validate, reload"
ssh "$HOST" "grep -q 'BEGIN EINVOICE VELAGRID MANAGED SITE' '$CADDYFILE' || { cp -a '$CADDYFILE' '$CADDYFILE.bak.\$(date +%Y%m%d%H%M%S)'; printf '\n' >> '$CADDYFILE'; cat '$REMOTE_DIR/deploy/Caddyfile.einvoice' >> '$CADDYFILE'; }
  docker exec '$CADDY_CONTAINER' caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
  docker exec '$CADDY_CONTAINER' caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile"

echo "==> Public smoke check"
for path in /healthz / /robots.txt /sitemap.xml /llms.txt /api/v1/health; do
  printf '%-16s ' "$path"; curl -s -o /dev/null -w '%{http_code}\n' "https://einvoice.velagridlabs.com$path"
done
