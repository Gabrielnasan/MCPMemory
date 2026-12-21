"""Create append-only operation log tables (memories, versions, events, receipts, jobs).

Revision ID: 0003_operation_log_schema
Revises: 0002_identity_projects_rls
Create Date: 2026-12-21 16:05:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_operation_log_schema"
down_revision: str | None = "0002_identity_projects_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE memories (
                project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                id UUID NOT NULL,
                current_version BIGINT NOT NULL CHECK (current_version >= 1),
                memory_type TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'active'
                    CHECK (state IN ('active', 'deleted')),
                created_by UUID NOT NULL REFERENCES users(id),
                created_rev BIGINT NOT NULL CHECK (created_rev >= 1),
                updated_rev BIGINT NOT NULL CHECK (updated_rev >= 1),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, generation, id)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE memory_versions (
                project_id UUID NOT NULL,
                generation BIGINT NOT NULL,
                memory_id UUID NOT NULL,
                version BIGINT NOT NULL CHECK (version >= 1),
                event_rev BIGINT NOT NULL CHECK (event_rev >= 1),
                author_id UUID NOT NULL REFERENCES users(id),
                memory_type TEXT NOT NULL,
                title TEXT NULL,
                body TEXT NULL,
                components JSONB NOT NULL DEFAULT '[]'::jsonb,
                task TEXT NULL,
                branch TEXT NULL,
                commit_sha TEXT NULL,
                purged_at TIMESTAMPTZ NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, generation, memory_id, version),
                FOREIGN KEY (project_id, generation, memory_id)
                    REFERENCES memories(project_id, generation, id) ON DELETE CASCADE,
                CHECK (
                    (purged_at IS NULL AND title IS NOT NULL AND body IS NOT NULL)
                    OR (purged_at IS NOT NULL AND title IS NULL AND body IS NULL)
                )
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE events (
                project_id UUID NOT NULL,
                generation BIGINT NOT NULL,
                rev BIGINT NOT NULL CHECK (rev >= 1),
                operation_id UUID NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('create', 'update', 'delete')),
                actor_id UUID NOT NULL REFERENCES users(id),
                actor_username TEXT NOT NULL,
                memory_id UUID NOT NULL,
                item_version BIGINT NOT NULL,
                base_rev BIGINT NOT NULL CHECK (base_rev >= 0),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, generation, rev),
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
            CREATE TABLE receipts (
                project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                actor_id UUID NOT NULL REFERENCES users(id),
                operation_id UUID NOT NULL,
                request_hash CHAR(64) NOT NULL,
                event_rev BIGINT NOT NULL CHECK (event_rev >= 1),
                item_version BIGINT NOT NULL CHECK (item_version >= 1),
                head_at_commit BIGINT NOT NULL CHECK (head_at_commit >= 1),
                previous_head BIGINT NOT NULL CHECK (previous_head >= 0),
                behind_at_submit BOOLEAN NOT NULL,
                sync_required BOOLEAN NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, generation, actor_id, operation_id)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE jobs (
                id UUID PRIMARY KEY,
                project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                memory_id UUID NOT NULL,
                item_version BIGINT NOT NULL CHECK (item_version >= 1),
                kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'done', 'discarded')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (project_id, generation, memory_id, item_version, kind)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_jobs_status_created_at
                ON jobs (status, created_at)
            """
        )
    )

    for table in ("memories", "memory_versions", "events", "jobs"):
        op.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        op.execute(
            sa.text(
                f"""
                CREATE POLICY {table}_select_member ON {table}
                    FOR SELECT
                    USING (app_is_project_member(project_id, NULL))
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                CREATE POLICY {table}_insert_writer ON {table}
                    FOR INSERT
                    WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
                """
            )
        )
        op.execute(
            sa.text(
                f"""
                CREATE POLICY {table}_update_writer ON {table}
                    FOR UPDATE
                    USING (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
                    WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
                """
            )
        )

    op.execute(sa.text("ALTER TABLE receipts ENABLE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            """
            CREATE POLICY receipts_select_own ON receipts
                FOR SELECT
                USING (
                    actor_id = app_current_user_id()
                    AND app_is_project_member(project_id, NULL)
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY receipts_insert_own_writer ON receipts
                FOR INSERT
                WITH CHECK (
                    actor_id = app_current_user_id()
                    AND app_is_project_member(project_id, ARRAY['collaborator', 'owner'])
                )
            """
        )
    )


def downgrade() -> None:
    for table in ("jobs", "receipts", "events", "memory_versions", "memories"):
        op.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))
