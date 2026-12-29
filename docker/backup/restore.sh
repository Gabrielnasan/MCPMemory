#!/usr/bin/env sh
set -eu

# Isolated restore procedure for MCPMemory backups (F12).
# Refuses to overwrite a database unless MEM_CONFIRM_ISOLATED_RESTORE=1 is set.

DUMP_FILE="${1:-}"
if [ -z "$DUMP_FILE" ]; then
  echo "Usage: restore.sh <path-to-mem_*.dump>" >&2
  exit 2
fi

: "${PGHOST:?PGHOST must be set}"
: "${PGUSER:?PGUSER must be set}"
: "${PGDATABASE:?PGDATABASE must be set}"

if [ "${MEM_CONFIRM_ISOLATED_RESTORE:-0}" != "1" ]; then
  echo "Refusing restore: set MEM_CONFIRM_ISOLATED_RESTORE=1 for isolated target DB '${PGDATABASE}'." >&2
  exit 2
fi

if [ ! -f "$DUMP_FILE" ]; then
  echo "Dump file not found: ${DUMP_FILE}" >&2
  exit 2
fi

CHECKSUM_FILE="${DUMP_FILE}.sha256"
if [ ! -f "$CHECKSUM_FILE" ]; then
  echo "Missing SHA-256 checksum file: ${CHECKSUM_FILE}" >&2
  exit 2
fi

sha256sum -c "$CHECKSUM_FILE"
pg_restore --list "$DUMP_FILE" >/dev/null
pg_restore --no-owner --no-privileges --clean --if-exists --dbname="$PGDATABASE" "$DUMP_FILE"

if [ -n "${MEM_LIFECYCLE_LEDGER:-}" ]; then
  if [ ! -f "$MEM_LIFECYCLE_LEDGER" ]; then
    echo "Lifecycle ledger not found: ${MEM_LIFECYCLE_LEDGER}" >&2
    exit 2
  fi
  mem-server-admin reapply-lifecycle --ledger "$MEM_LIFECYCLE_LEDGER"
  mem-server-admin verify-purged
fi

echo "Isolated restore completed on database '${PGDATABASE}'."
