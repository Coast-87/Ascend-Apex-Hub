#!/usr/bin/env bash
set -euo pipefail

# Daily PostgreSQL (+ optional snapshot) backup wrapper with integrity verification and retention rotation.
# Reuses scripts/backup.sh so backup format stays identical to manual operations.

umask 077
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
APP_DIR=${APEX_APP_DIR:-$(cd -- "$SCRIPT_DIR/.." && pwd)}
BACKUP_DIR=${APEX_BACKUP_DIR:-"$HOME/backups/apex-hub"}
RETENTION_DAYS=${APEX_BACKUP_RETENTION_DAYS:-14}
STAMP=$(date -u +%Y%m%d-%H%M%S)
DEST="${BACKUP_DIR}/apex-${STAMP}.dump"

mkdir -p -- "$BACKUP_DIR"
cd -- "$APP_DIR"

"$SCRIPT_DIR/backup.sh" "$DEST"

if [[ ! -s "$DEST" ]]; then
    printf '[ERROR] Backup file is empty: %s\n' "$DEST" >&2
    exit 1
fi

docker compose exec -T postgres pg_restore --list < "$DEST" > /dev/null
SIZE=$(du -h -- "$DEST" | cut -f1)
printf '[OK] Verified backup %s (%s)\n' "$DEST" "$SIZE"

if [[ "$RETENTION_DAYS" =~ ^[0-9]+$ && "$RETENTION_DAYS" -gt 0 ]]; then
    find "$BACKUP_DIR" -maxdepth 1 -type f \( \
        -name 'apex-*.dump' -o \
        -name 'apex-*.dump.snapshots.tar.gz' -o \
        -name 'code-*.tar.gz' \
    \) -mtime "+${RETENTION_DAYS}" -print -delete
fi
