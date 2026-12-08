#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
project_name="apex-smoke-$$-$RANDOM"
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export APEX_HTTP_PORT=0

compose() {
    docker compose --project-name "$project_name" "$@"
}

cleanup() {
    local result=$?
    if (( result != 0 )); then
        compose logs --no-color || true
    fi
    compose down --volumes
}
trap cleanup EXIT

compose up --build --wait --wait-timeout 90
base_url="http://$(compose port api 8000)"
curl -fsS --max-time 10 "$base_url/health/live"
curl -fsS --max-time 10 "$base_url/health/ready"
compose exec -T api alembic current --check-heads
compose exec -T api alembic check

sharing_policy=$(compose exec -T postgres psql -X -U apex -d apex -Atq -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
INSERT INTO spaces (slug) VALUES ('synthetic-smoke-test') RETURNING sharing_policy;
ROLLBACK;
SQL
)
if [[ "$sharing_policy" != private ]]; then
    printf 'Unexpected default sharing policy: %s\n' "$sharing_policy" >&2
    exit 1
fi

compose stop postgres
curl -fsS --max-time 10 "$base_url/health/live"
readiness_status=$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "$base_url/health/ready")
if [[ "$readiness_status" != 503 ]]; then
    printf 'Expected readiness 503 during database outage, got %s\n' "$readiness_status" >&2
    exit 1
fi

compose start --wait --wait-timeout 60 postgres
curl -fsS --max-time 10 "$base_url/health/ready"
printf '\nSmoke test passed.\n'
