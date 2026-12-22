#!/usr/bin/env bash
# Dump the database to $BACKUP_DIR (default ~/claim-game-backups) and keep the
# newest $BACKUP_KEEP dumps (default 30). Run before every deploy by update.sh
# and daily by deploy/systemd/claim-game-backup.timer.
#
# Restore one into the running database (it replaces what is there):
#   podman compose -f docker-compose.yaml exec -T db \
#     sh -c 'pg_restore --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < <dump>
set -euo pipefail

cd "$(dirname "$0")/.."

backup_dir="${BACKUP_DIR:-$HOME/claim-game-backups}"
keep="${BACKUP_KEEP:-30}"
mkdir -p "$backup_dir"
chmod 700 "$backup_dir"

name="claim-game-$(date -u +%Y%m%dT%H%M%SZ)${1:+-$1}.dump"
partial="$backup_dir/.$name.partial"
# Written under a temporary name first, so a dump that fails halfway never
# looks like a backup.
podman compose -f docker-compose.yaml exec -T db \
  sh -c 'pg_dump --format=custom -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$partial"
mv "$partial" "$backup_dir/$name"
echo "Backed up the database to $backup_dir/$name ($(du -h "$backup_dir/$name" | cut -f1))"

# Oldest first; everything but the newest $keep goes.
ls -1 "$backup_dir"/claim-game-*.dump | head -n "-$keep" | while read -r old; do
  rm -f -- "$old"
done
