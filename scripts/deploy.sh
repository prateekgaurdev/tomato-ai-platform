#!/usr/bin/env bash
# Build and start everything, or update a running copy without dropping requests. Run it on the server.
# One gateway is replaced at a time: open streams finish on the old copy while the other takes new requests.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "No .env yet. Run: python3 scripts/make_env.py SITE_ADDRESS=your.domain PUBLIC_URL=https://your.domain"; exit 1; }
docker compose build --quiet gateway-a                       # every service uses this one image
docker compose up -d --wait postgres redis mockllm
docker compose run --rm seed
for s in gateway-a gateway-b control agent; do docker compose up -d --no-deps --wait "$s"; done
docker compose up -d --no-deps worker evals caddy
docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile 2>/dev/null || true
docker image prune -f --filter label=com.docker.compose.project=tomato >/dev/null
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
