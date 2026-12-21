"""Enforce least-privilege schema permissions for the runtime database role.

Revision ID: 0001_least_privilege_baseline
Revises:
Create Date: 2026-12-21 10:20:00.000000
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_least_privilege_baseline"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_APP_ROLE_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _get_validated_app_role() -> str:
    ctx_config = op.get_context().config
    if ctx_config is None:
        msg = "Alembic context configuration is unavailable."
        raise RuntimeError(msg)
    role = ctx_config.attributes.get("validated_app_role")
    if not isinstance(role, str) or not _APP_ROLE_PATTERN.fullmatch(role):
        msg = "Validated runtime role name missing from Alembic context."
        raise ValueError(msg)
    return role


def _quote_role(role: str) -> str:
    bind = op.get_bind()
    return str(bind.dialect.identifier_preparer.quote(role))


def upgrade() -> None:
    bind = op.get_bind()
    app_role = _get_validated_app_role()

    role_row = bind.execute(
        sa.text(
            """
            SELECT rolsuper, rolbypassrls
            FROM pg_roles
            WHERE rolname = :role_name
            """
        ),
        {"role_name": app_role},
    ).fetchone()

    if role_row is None:
        msg = f"Runtime database role {app_role!r} does not exist."
        raise RuntimeError(msg)

    is_superuser, can_bypass_rls = bool(role_row[0]), bool(role_row[1])
    if is_superuser or can_bypass_rls:
        msg = (
            f"Runtime database role {app_role!r} must have NOSUPERUSER and NOBYPASSRLS "
            "before applying migrations."
        )
        raise RuntimeError(msg)

    quoted_role = _quote_role(app_role)
    op.execute(sa.text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
    op.execute(sa.text(f"GRANT USAGE ON SCHEMA public TO {quoted_role}"))
    op.execute(
        sa.text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {quoted_role}"
        )
    )
    op.execute(
        sa.text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"GRANT USAGE, SELECT ON SEQUENCES TO {quoted_role}"
        )
    )


def downgrade() -> None:
    app_role = _get_validated_app_role()
    quoted_role = _quote_role(app_role)

    # Role identifier is validated against _APP_ROLE_PATTERN and quoted by the SQLAlchemy dialect.
    revoke_sequences_ddl = (
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "  # noqa: S608
        f"REVOKE USAGE, SELECT ON SEQUENCES FROM {quoted_role}"
    )
    op.execute(sa.text(revoke_sequences_ddl))
    op.execute(
        sa.text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {quoted_role}"
        )
    )
    op.execute(sa.text(f"REVOKE USAGE ON SCHEMA public FROM {quoted_role}"))
    # Intentionally asymmetric: CREATE ON SCHEMA public is never re-granted to PUBLIC
    # on downgrade to avoid weakening database isolation.
