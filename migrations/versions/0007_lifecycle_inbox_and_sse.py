"""Add lifecycle audit log, persistent inbox notifications and owner soft-delete RLS fix.

Revision ID: 0007_lifecycle_inbox_and_sse
Revises: 0006_knowledge_graph_relations
Create Date: 2026-12-29 11:20:00.000000
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_lifecycle_inbox_and_sse"
down_revision: str | None = "0006_knowledge_graph_relations"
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
    app_role = _get_validated_app_role()
    quoted_role = _quote_role(app_role)

    # Helper allowing WITH CHECK on soft-delete without exposing already-deleted projects.
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_is_project_owner_membership(target_project_id UUID)
            RETURNS BOOLEAN
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT EXISTS (
                    SELECT 1
                    FROM project_memberships AS pm
                    JOIN users AS u ON u.id = pm.user_id
                    WHERE pm.project_id = target_project_id
                      AND pm.user_id = app_current_user_id()
                      AND u.status = 'active'
                      AND pm.role = 'owner'
                );
            $$
            """
        )
    )
    op.execute(sa.text("REVOKE ALL ON FUNCTION app_is_project_owner_membership(UUID) FROM PUBLIC"))
    op.execute(
        sa.text(f"GRANT EXECUTE ON FUNCTION app_is_project_owner_membership(UUID) TO {quoted_role}")
    )

    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_soft_delete_project(target_project_id UUID)
            RETURNS BOOLEAN
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            BEGIN
                IF NOT app_is_project_owner_membership(target_project_id) THEN
                    RAISE EXCEPTION 'Only active project owners may delete a project.'
                        USING ERRCODE = '42501';
                END IF;
                UPDATE projects
                SET state = 'deleted', updated_at = now()
                WHERE id = target_project_id
                  AND state <> 'deleted';
                RETURN FOUND;
            END;
            $$
            """
        )
    )
    op.execute(sa.text("REVOKE ALL ON FUNCTION app_soft_delete_project(UUID) FROM PUBLIC"))
    op.execute(sa.text(f"GRANT EXECUTE ON FUNCTION app_soft_delete_project(UUID) TO {quoted_role}"))

    # Allow owner cleanup / deletion of old-generation memories, events, versions and relations.
    op.execute(
        sa.text(
            """
            CREATE POLICY memories_delete_owner ON memories
                FOR DELETE
                USING (app_is_project_owner_membership(project_id))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY memory_versions_delete_owner ON memory_versions
                FOR DELETE
                USING (app_is_project_owner_membership(project_id))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY relations_delete_owner ON relations
                FOR DELETE
                USING (app_is_project_owner_membership(project_id))
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE project_lifecycle_log (
                id UUID PRIMARY KEY,
                project_id UUID NOT NULL,
                action TEXT NOT NULL CHECK (action IN ('archive', 'restore', 'clear', 'delete')),
                new_generation BIGINT NOT NULL CHECK (new_generation >= 1),
                actor_id UUID NOT NULL REFERENCES users(id),
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_project_lifecycle_log_project
                ON project_lifecycle_log (project_id, recorded_at DESC)
            """
        )
    )
    op.execute(sa.text("ALTER TABLE project_lifecycle_log ENABLE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            """
            CREATE POLICY project_lifecycle_log_select_member ON project_lifecycle_log
                FOR SELECT
                USING (app_is_project_member(project_id, NULL))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_lifecycle_log_insert_owner ON project_lifecycle_log
                FOR INSERT
                WITH CHECK (
                    actor_id = app_current_user_id()
                    AND app_is_project_owner_membership(project_id)
                )
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE inbox_notifications (
                id UUID PRIMARY KEY,
                project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                generation BIGINT NOT NULL CHECK (generation >= 1),
                rev BIGINT NOT NULL CHECK (rev >= 1),
                recipient_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                delivered_at TIMESTAMPTZ NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                UNIQUE (project_id, generation, rev, recipient_user_id)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_inbox_notifications_recipient_unread
                ON inbox_notifications (recipient_user_id, created_at ASC)
                WHERE delivered_at IS NULL
            """
        )
    )
    op.execute(sa.text("ALTER TABLE inbox_notifications ENABLE ROW LEVEL SECURITY"))
    op.execute(
        sa.text(
            """
            CREATE POLICY inbox_notifications_select_own ON inbox_notifications
                FOR SELECT
                USING (
                    recipient_user_id = app_current_user_id()
                    AND app_is_project_member(project_id, NULL)
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY inbox_notifications_update_own ON inbox_notifications
                FOR UPDATE
                USING (recipient_user_id = app_current_user_id())
                WITH CHECK (recipient_user_id = app_current_user_id())
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY inbox_notifications_insert_writer ON inbox_notifications
                FOR INSERT
                WITH CHECK (app_is_project_member(project_id, ARRAY['collaborator', 'owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY inbox_notifications_delete_owner ON inbox_notifications
                FOR DELETE
                USING (app_is_project_owner_membership(project_id))
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS inbox_notifications"))
    op.execute(sa.text("DROP TABLE IF EXISTS project_lifecycle_log"))
    op.execute(sa.text("DROP POLICY IF EXISTS relations_delete_owner ON relations"))
    op.execute(sa.text("DROP POLICY IF EXISTS memory_versions_delete_owner ON memory_versions"))
    op.execute(sa.text("DROP POLICY IF EXISTS memories_delete_owner ON memories"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS app_soft_delete_project(UUID)"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS app_is_project_owner_membership(UUID)"))
