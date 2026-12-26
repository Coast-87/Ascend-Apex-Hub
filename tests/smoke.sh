#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
project_name="apex-smoke-$$-$RANDOM"
backup_dir=$(mktemp -d)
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
    rm -f -- "$backup_dir/hub.dump" "$backup_dir/hub.dump.snapshots.tar.gz"
    rmdir -- "$backup_dir"
}
trap cleanup EXIT

compose up --build --wait --wait-timeout 90
base_url="http://$(compose port api 8000)"
curl -fsS --max-time 10 "$base_url/health/live"
curl -fsS --max-time 10 "$base_url/health/ready"
compose run --rm --no-deps migrate alembic current --check-heads
compose run --rm --no-deps migrate alembic check

sharing_policy=$(compose exec -T postgres psql -X -U apex -d apex -Atq -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO spaces (slug) VALUES ('synthetic-smoke-test') RETURNING sharing_policy;
SQL
)
if [[ "$sharing_policy" != private ]]; then
    printf 'Unexpected default sharing policy: %s\n' "$sharing_policy" >&2
    exit 1
fi

COMPOSE_PROJECT_NAME="$project_name" bash scripts/backup.sh "$backup_dir/hub.dump"
COMPOSE_PROJECT_NAME="$project_name" bash scripts/restore.sh "$backup_dir/hub.dump" smoke_restore
restored_space=$(compose exec -T postgres psql -X -U apex -d smoke_restore -Atq -v ON_ERROR_STOP=1 \
    -c "SELECT sharing_policy FROM spaces WHERE slug = 'synthetic-smoke-test'")
if [[ "$restored_space" != private ]]; then
    printf 'The staging restore does not contain the expected private space.\n' >&2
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
