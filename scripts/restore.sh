#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! -f "$1" || ! "$2" =~ ^[a-z_][a-z0-9_]{0,62}$ || "$2" == apex ]]; then
    printf 'Usage: %s <backup-file> <new-staging-database>\n' "$0" >&2
    exit 2
fi

archive=$1
staging_db=$2
docker compose exec -T postgres pg_restore --list < "$archive" > /dev/null
docker compose exec -T postgres createdb --username=apex --template=template0 "$staging_db"
docker compose exec -T postgres pg_restore --username=apex --dbname="$staging_db" \
    --single-transaction --exit-on-error --no-owner < "$archive"
printf 'Restored into staging database %s\n' "$staging_db"
