#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || -e "$1" ]]; then
    printf 'Usage: %s <new-backup-file>\n' "$0" >&2
    exit 2
fi

umask 077
destination=$1
scratch=$(mktemp "${destination}.partial.XXXXXXXX")
trap 'rm -f -- "$scratch"' EXIT
docker compose exec -T postgres pg_dump --username=apex --dbname=apex --format=custom > "$scratch"
ln -- "$scratch" "$destination"
printf 'Database backup written to %s\n' "$destination"
