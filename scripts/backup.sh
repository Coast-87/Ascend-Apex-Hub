#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || -e "$1" ]]; then
    printf 'Usage: %s <new-backup-file>\n' "$0" >&2
    exit 2
fi

umask 077
destination=$1
snapshot_dir=${APEX_SNAPSHOT_DIR:-./data/snapshots}
snapshot_dest="${destination}.snapshots.tar.gz"
if [[ -d "$snapshot_dir" && -e "$snapshot_dest" ]]; then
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

if [[ -d "$snapshot_dir" ]]; then
    snap_scratch=$(mktemp "${snapshot_dest}.partial.XXXXXXXX")
    tar -czf "$snap_scratch" -C "$snapshot_dir" .
    ln -- "$snap_scratch" "$snapshot_dest"
    printf 'Snapshot archive written to %s\n' "$snapshot_dest"
fi
