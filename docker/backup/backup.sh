#!/usr/bin/env sh
set -eu

: "${PGHOST:?PGHOST must be set}"
: "${PGUSER:?PGUSER must be set}"
: "${PGDATABASE:?PGDATABASE must be set}"

BACKUP_DIR="${MEM_BACKUP_DIR:-/backups}"
RETENTION_DAYS="${MEM_BACKUP_RETENTION_DAYS:-14}"

case "$RETENTION_DAYS" in
  ''|*[!0-9]*)
    echo "MEM_BACKUP_RETENTION_DAYS must be a non-negative integer" >&2
    exit 1
    ;;
esac

mkdir -p "$BACKUP_DIR"

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
tmp_file="${BACKUP_DIR}/mem_${timestamp}.dump.tmp"
final_file="${BACKUP_DIR}/mem_${timestamp}.dump"
checksum_file="${final_file}.sha256"

cleanup() {
  rm -f "$tmp_file"
}
trap cleanup EXIT INT TERM

pg_dump --format=custom --no-owner --no-privileges --file="$tmp_file"
pg_restore --list "$tmp_file" >/dev/null

mv "$tmp_file" "$final_file"
sha256sum "$final_file" > "$checksum_file"
chmod 600 "$final_file" "$checksum_file"

find "$BACKUP_DIR" -maxdepth 1 -type f \( -name 'mem_*.dump' -o -name 'mem_*.dump.sha256' \) \
  -mtime "+${RETENTION_DAYS}" -delete

echo "Backup completed: ${final_file} (retention: ${RETENTION_DAYS} days)"
