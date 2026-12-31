#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
container="apex-db-test-$$-$RANDOM"
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
api_password=$(openssl rand -hex 24)
worker_password=$(openssl rand -hex 24)

cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run --detach --rm --name "$container" \
    --publish 127.0.0.1::5432 --env POSTGRES_PASSWORD \
    --env POSTGRES_USER=apex --env POSTGRES_DB=apex postgres:17-alpine >/dev/null

for ((attempt = 0; attempt < 60; attempt++)); do
    if docker exec "$container" pg_isready -q -h 127.0.0.1 -U apex -d apex; then
        break
    fi
    sleep 1
done
if (( attempt == 60 )); then
    docker logs "$container"
    exit 1
fi

endpoint=$(docker port "$container" 5432/tcp)
export APEX_TEST_DB_URL="postgresql+psycopg://apex:$POSTGRES_PASSWORD@$endpoint/apex"
export APEX_TEST_API_DB_URL="postgresql+psycopg://apex_api:$api_password@$endpoint/apex"
export APEX_TEST_WORKER_DB_URL="postgresql+psycopg://apex_worker:$worker_password@$endpoint/apex"
export APEX_GOVERNANCE_TEST_URL="$APEX_TEST_DB_URL"
export APEX_PUBLISHER_TEST_DB="$APEX_TEST_DB_URL"

APEX_DATABASE_URL="$APEX_TEST_DB_URL" uv run --locked alembic upgrade head
APEX_DATABASE_URL="$APEX_TEST_DB_URL" APEX_API_PASSWORD="$api_password" APEX_WORKER_PASSWORD="$worker_password" \
    uv run --locked python -m app.admin provision-local-api
APEX_DATABASE_URL="$APEX_TEST_DB_URL" uv run --locked alembic check
uv run --locked python -m pytest -q

if [[ "${APEX_WORKBENCH_E2E:-0}" == 1 ]]; then
    PYTHONPATH=. uv run --locked python tests/workbench.py
fi
