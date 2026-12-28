"""Add weighted PostgreSQL tsvector column and partial GIN index for text search.

Revision ID: 0005_text_search_tsvector
Revises: 0004_versioning_and_tombstones
Create Date: 2026-12-28 14:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_text_search_tsvector"
down_revision: str | None = "0004_versioning_and_tombstones"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE memory_versions ADD COLUMN search_tsv TSVECTOR NULL"))
    op.execute(
        sa.text(
            """
            UPDATE memory_versions
            SET search_tsv =
                setweight(to_tsvector('simple', COALESCE(title, '')), 'A')
                || setweight(
                    to_tsvector(
                        'simple',
                        COALESCE(
                            (
                                SELECT string_agg(elem, ' ')
                                FROM jsonb_array_elements_text(components) AS elem
                            ),
                            ''
                        )
                        || ' '
                        || COALESCE(task, '')
                    ),
                    'B'
                )
                || setweight(to_tsvector('simple', COALESCE(body, '')), 'C')
            WHERE purged_at IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_memory_versions_search_tsv
                ON memory_versions USING GIN (search_tsv)
                WHERE purged_at IS NULL
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS ix_memory_versions_search_tsv"))
    op.execute(sa.text("ALTER TABLE memory_versions DROP COLUMN IF EXISTS search_tsv"))
