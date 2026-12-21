#!/usr/bin/env bash
set -euo pipefail

: "${MEM_OWNER_DB_PASSWORD:?MEM_OWNER_DB_PASSWORD must be set}"
: "${MEM_APP_DB_PASSWORD:?MEM_APP_DB_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  -v owner_password="$MEM_OWNER_DB_PASSWORD" \
  -v app_password="$MEM_APP_DB_PASSWORD" <<'SQL'
CREATE ROLE mem_owner LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'owner_password';
CREATE ROLE mem_app LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD :'app_password';
CREATE DATABASE mem OWNER mem_owner;
SQL
