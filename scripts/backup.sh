#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || -e "$1" ]]; then
    printf 'Usage: %s <new-backup-file>\n' "$0" >&2
    exit 2
fi

umask 077
destination=$1
snapshot_dir=${APEX_SNAPSHOT_DIR:-}
snapshot_dest="${destination}.snapshots.tar.gz"
if [[ -e "$snapshot_dest" ]]; then
    printf 'Snapshot backup target already exists: %s\n' "$snapshot_dest" >&2
    exit 2
fi

scratch=$(mktemp "${destination}.partial.XXXXXXXX")
snap_scratch=""
cleanup() {
    rm -f -- "$scratch"
    if [[ -n "$snap_scratch" ]]; then
        rm -f -- "$snap_scratch"
    fi
}
trap cleanup EXIT

docker compose exec -T postgres pg_dump --username=apex --dbname=apex --format=custom > "$scratch"
ln -- "$scratch" "$destination"
printf 'Database backup written to %s\n' "$destination"

snap_scratch=$(mktemp "${snapshot_dest}.partial.XXXXXXXX")
if [[ -n "$snapshot_dir" ]]; then
    tar -czf "$snap_scratch" -C "$snapshot_dir" .
else
    # Compose stores runtime files on a named volume, outside the host checkout.
    docker compose exec -T api tar -czf - -C /var/lib/apex/snapshots . > "$snap_scratch"
fi
tar -tzf "$snap_scratch" >/dev/null
ln -- "$snap_scratch" "$snapshot_dest"
printf 'Snapshot archive written to %s\n' "$snapshot_dest"
