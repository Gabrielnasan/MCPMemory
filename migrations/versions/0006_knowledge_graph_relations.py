"""Create explicit versioned knowledge graph relations table and relation_data column.

Revision ID: 0006_knowledge_graph_relations
Revises: 0005_text_search_tsvector
Create Date: 2026-12-28 14:55:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_knowledge_graph_relations"
down_revision: str | None = "0005_text_search_tsvector"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE memory_versions ADD COLUMN relation_data JSONB NULL"))
    op.execute(
        sa.text(
            """
            CREATE TABLE relations (
                project_id UUID NOT NULL,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                relation_id UUID NOT NULL,
                current_version BIGINT NOT NULL CHECK (current_version >= 1),
                source_id UUID NOT NULL,
                source_version BIGINT NOT NULL CHECK (source_version >= 1),
                relation_type TEXT NOT NULL CHECK (
                    relation_type IN (
                        'DEPENDE_DE', 'TESTA', 'IMPLEMENTA', 'SUBSTITUI', 'CONTRADIZ'
                    )
                ),
                target_id UUID NOT NULL,
                target_version BIGINT NOT NULL CHECK (target_version >= 1),
                evidence TEXT NULL,
                author_id UUID NOT NULL REFERENCES users(id),
                author_username TEXT NOT NULL,
                event_rev BIGINT NOT NULL CHECK (event_rev >= 1),
                state TEXT NOT NULL CHECK (
                    state IN ('active', 'needs_revalidation', 'deleted')
                ),
                purged_at TIMESTAMPTZ NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, generation, relation_id),
                FOREIGN KEY (project_id, generation, source_id)
                    REFERENCES memories(project_id, generation, id) ON DELETE CASCADE,
                FOREIGN KEY (project_id, generation, target_id)
                    REFERENCES memories(project_id, generation, id) ON DELETE CASCADE,
                CHECK (source_id <> target_id),
                CHECK (
                    (state = 'deleted' AND evidence IS NULL AND purged_at IS NOT NULL)
                    OR (state <> 'deleted' AND evidence IS NOT NULL AND purged_at IS NULL)
                )
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_relations_source
                ON relations (project_id, generation, source_id, relation_type)
                WHERE state = 'active'
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_relations_target
                ON relations (project_id, generation, target_id, relation_type)
                WHERE state = 'active'
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX uq_relations_active_triple
                ON relations (project_id, generation, source_id, relation_type, target_id)
                WHERE state IN ('active', 'needs_revalidation')
            """
        )
    )

    op.execute(sa.text("ALTER TABLE relations ENABLE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            """
            CREATE POLICY relations_select_member ON relations
                FOR SELECT
                USING (app_is_project_member(project_id, NULL))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY relations_insert_writer ON relations
                FOR INSERT
                WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY relations_update_writer ON relations
                FOR UPDATE
                USING (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
                WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS relations"))
    op.execute(sa.text("ALTER TABLE memory_versions DROP COLUMN IF EXISTS relation_data"))
