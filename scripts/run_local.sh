#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
command -v docker >/dev/null || { echo "Docker Engine 및 Compose 필요" >&2; exit 1; }
project="${COMPOSE_PROJECT_NAME:-haejwo-local}"
export ORIGIN="${ORIGIN:-http://localhost:${PORT:-8000}}"
network="${HAEJWO_NETWORK:-haejwo-local-integration}"
sh scripts/resolve_dependencies.sh
docker network inspect "$network" >/dev/null 2>&1 || docker network create "$network" >/dev/null
docker compose -p "$project" up --build -d --wait
printf '\nSwagger: http://localhost:%s/docs\n' "${PORT:-8000}"
docker compose -p "$project" exec -T api python -m scripts.smoke --url http://localhost:8000 --origin "$ORIGIN" || { echo "Smoke 실패. docker compose logs api worker beat 확인"; exit 1; }
