"""Add optional memory_embeddings table using standard DOUBLE PRECISION[] with RLS.

Revision ID: 0008_optional_embeddings
Revises: 0007_lifecycle_inbox_and_sse
Create Date: 2026-12-31 09:20:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_optional_embeddings"
down_revision: str | None = "0007_lifecycle_inbox_and_sse"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE memory_embeddings (
                project_id UUID NOT NULL,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                memory_id UUID NOT NULL,
                item_version BIGINT NOT NULL CHECK (item_version >= 1),
                model_name TEXT NOT NULL,
                model_revision TEXT NOT NULL,
                dimensions INTEGER NOT NULL CHECK (dimensions >= 1 AND dimensions <= 4096),
                normalized BOOLEAN NOT NULL DEFAULT TRUE CHECK (normalized = TRUE),
                embedding DOUBLE PRECISION[] NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (
                    project_id, generation, memory_id, item_version, model_name, model_revision
                ),
                FOREIGN KEY (project_id, generation, memory_id, item_version)
                    REFERENCES memory_versions(project_id, generation, memory_id, version)
                    ON DELETE CASCADE
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_memory_embeddings_lookup
                ON memory_embeddings (
                    project_id, generation, model_name, model_revision, dimensions
                )
            """
        )
    )
    op.execute(sa.text("ALTER TABLE memory_embeddings ENABLE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            """
            CREATE POLICY memory_embeddings_select_member ON memory_embeddings
                FOR SELECT
                USING (app_is_project_member(project_id, NULL))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY memory_embeddings_insert_writer ON memory_embeddings
                FOR INSERT
                WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY memory_embeddings_update_writer ON memory_embeddings
                FOR UPDATE
                USING (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
                WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY memory_embeddings_delete_writer_or_owner ON memory_embeddings
                FOR DELETE
                USING (
                    app_is_project_member(project_id, ARRAY['collaborator', 'owner'])
                    OR app_is_project_owner_membership(project_id)
                )
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS memory_embeddings"))
