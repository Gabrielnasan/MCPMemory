"""Alembic migration environment configured for PostgreSQL online execution."""

from logging.config import fileConfig
import os
import re

from alembic import context
from sqlalchemy import create_engine, pool

APP_ROLE_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
DEFAULT_APP_ROLE = "mem_app"

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = None


def _resolve_database_url() -> str:
    attr_url = config.attributes.get("database_url")
    if isinstance(attr_url, str) and attr_url.strip():
        return attr_url.strip()

    env_url = os.environ.get("MEM_MIGRATION_DATABASE_URL", "").strip()
    if env_url:
        return env_url

    msg = "Database URL not configured; set MEM_MIGRATION_DATABASE_URL before running migrations."
    raise RuntimeError(msg)


def _resolve_app_role() -> str:
    attr_role = config.attributes.get("app_role")
    if isinstance(attr_role, str) and attr_role.strip():
        role = attr_role.strip()
    else:
        role = os.environ.get("MEM_APP_DB_ROLE", DEFAULT_APP_ROLE).strip() or DEFAULT_APP_ROLE

    if not APP_ROLE_PATTERN.fullmatch(role):
        msg = "Invalid PostgreSQL runtime role name."
        raise ValueError(msg)
    return role


def run_migrations_online() -> None:
    """Run migrations in online mode against a live PostgreSQL database."""
    database_url = _resolve_database_url()
    app_role = _resolve_app_role()
    config.attributes["validated_app_role"] = app_role

    connectable = create_engine(database_url, poolclass=pool.NullPool)
    try:
        with connectable.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        connectable.dispose()


if context.is_offline_mode():
    msg = "Offline migration mode is not supported; run migrations online against PostgreSQL."
    raise RuntimeError(msg)

run_migrations_online()
