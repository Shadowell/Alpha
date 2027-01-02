#!/usr/bin/env bash
set -euo pipefail

cd /opt/alpha

if [ ! -f .env ]; then
  echo "missing /opt/alpha/.env" >&2
  exit 1
fi

mkdir -p logs

echo "[deploy] docker compose build"
docker compose build

echo "[deploy] start postgres and wait until ready"
docker compose up -d postgres
for attempt in $(seq 1 30); do
  if docker compose exec -T postgres sh -c 'pg_isready -U "${POSTGRES_USER:-alpha}" -d "${POSTGRES_DB:-alpha}"' >/dev/null 2>&1; then
    echo "[deploy] postgres ready after ${attempt} checks"
    break
  fi
  if [ "$attempt" -eq 30 ]; then
    echo "[deploy] postgres readiness check failed" >&2
    docker compose logs --tail=80 postgres >&2 || true
    exit 1
  fi
  sleep 2
done

echo "[deploy] docker compose up -d --remove-orphans"
docker compose up -d --remove-orphans

echo "[deploy] health check (/api/health)"
for attempt in $(seq 1 60); do
  if curl -fsS --max-time 5 http://127.0.0.1:18888/api/health -o /dev/null -w '%{http_code}' 2>/dev/null | grep -qx '200'; then
    echo "[deploy] healthy after ${attempt} checks"
    docker compose ps
    exit 0
  fi
  sleep 2
done

echo "[deploy] health check failed" >&2
docker compose logs --tail=80 postgres >&2 || true
docker compose logs --tail=120 alpha >&2 || true
exit 1
