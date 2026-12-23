"""Add exclusive_key and source_refs columns plus partial unique index for active keys.

Revision ID: 0004_versioning_and_tombstones
Revises: 0003_operation_log_schema
Create Date: 2026-12-23 11:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_versioning_and_tombstones"
down_revision: str | None = "0003_operation_log_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE memories ADD COLUMN exclusive_key TEXT NULL"))
    op.execute(sa.text("ALTER TABLE memory_versions ADD COLUMN exclusive_key TEXT NULL"))
    op.execute(
        sa.text(
            "ALTER TABLE memory_versions ADD COLUMN source_refs JSONB NOT NULL DEFAULT '[]'::jsonb"
        )
    )
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX uq_memories_active_exclusive_key
                ON memories (project_id, generation, exclusive_key)
                WHERE state = 'active' AND exclusive_key IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS uq_memories_active_exclusive_key"))
    op.execute(sa.text("ALTER TABLE memory_versions DROP COLUMN IF EXISTS source_refs"))
    op.execute(sa.text("ALTER TABLE memory_versions DROP COLUMN IF EXISTS exclusive_key"))
    op.execute(sa.text("ALTER TABLE memories DROP COLUMN IF EXISTS exclusive_key"))
