"""Create identity, workspaces, projects, memberships, tokens and RLS policies.

Revision ID: 0002_identity_projects_rls
Revises: 0001_least_privilege_baseline
Create Date: 2026-12-21 15:05:00.000000
"""

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_identity_projects_rls"
down_revision: str | None = "0001_least_privilege_baseline"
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


def _grant_execute(signature: str, quoted_role: str) -> None:
    op.execute(sa.text(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC"))
    op.execute(sa.text(f"GRANT EXECUTE ON FUNCTION {signature} TO {quoted_role}"))


def upgrade() -> None:
    app_role = _get_validated_app_role()
    quoted_role = _quote_role(app_role)

    # 1. Core tables
    op.execute(
        sa.text(
            """
            CREATE TABLE users (
                id UUID PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'disabled')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE personal_access_tokens (
                id UUID PRIMARY KEY,
                user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                label TEXT NOT NULL,
                token_prefix TEXT NOT NULL,
                token_hash CHAR(64) NOT NULL UNIQUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                expires_at TIMESTAMPTZ NULL,
                revoked_at TIMESTAMPTZ NULL,
                last_used_at TIMESTAMPTZ NULL
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_personal_access_tokens_user_id
                ON personal_access_tokens (user_id)
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE workspaces (
                id UUID PRIMARY KEY,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                created_by UUID NOT NULL REFERENCES users(id),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE workspace_memberships (
                workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
                user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('reader', 'collaborator', 'owner')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (workspace_id, user_id)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_workspace_memberships_user_id
                ON workspace_memberships (user_id)
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE project_id_registry (
                project_id UUID PRIMARY KEY,
                registered_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE projects (
                id UUID PRIMARY KEY,
                workspace_id UUID NOT NULL REFERENCES workspaces(id),
                slug TEXT NOT NULL,
                name TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'active'
                    CHECK (state IN ('active', 'archived', 'deleted')),
                generation BIGINT NOT NULL DEFAULT 1 CHECK (generation >= 1),
                head_rev BIGINT NOT NULL DEFAULT 0 CHECK (head_rev >= 0),
                created_by UUID NOT NULL REFERENCES users(id),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX uq_projects_workspace_slug_active
                ON projects (workspace_id, slug)
                WHERE state <> 'deleted'
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_projects_workspace_id
                ON projects (workspace_id)
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TABLE project_memberships (
                project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('reader', 'collaborator', 'owner')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (project_id, user_id)
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE INDEX ix_project_memberships_user_id
                ON project_memberships (user_id)
            """
        )
    )

    # Ensure the append-only UUID registry cannot be cleared or mutated by the runtime role.
    op.execute(
        sa.text(
            f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE "
            f"ON TABLE project_id_registry FROM {quoted_role}"
        )
    )

    # 2. Helper functions (SECURITY DEFINER, locked search_path)
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_current_user_id()
            RETURNS UUID
            LANGUAGE sql
            STABLE
            SET search_path = public, pg_temp
            AS $$
                SELECT NULLIF(current_setting('app.user_id', true), '')::uuid;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_authenticate_token(p_token_hash TEXT)
            RETURNS TABLE (
                token_id UUID,
                user_id UUID,
                username TEXT,
                display_name TEXT
            )
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            BEGIN
                RETURN QUERY
                UPDATE personal_access_tokens AS pat
                SET last_used_at = now()
                FROM users AS u
                WHERE pat.token_hash = p_token_hash
                  AND pat.user_id = u.id
                  AND pat.revoked_at IS NULL
                  AND (pat.expires_at IS NULL OR pat.expires_at > now())
                  AND u.status = 'active'
                RETURNING pat.id, u.id, u.username, u.display_name;
            END;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_is_workspace_member(
                target_workspace_id UUID,
                allowed_roles TEXT[] DEFAULT NULL
            )
            RETURNS BOOLEAN
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT EXISTS (
                    SELECT 1
                    FROM workspace_memberships AS wm
                    JOIN users AS u ON u.id = wm.user_id
                    WHERE wm.workspace_id = target_workspace_id
                      AND wm.user_id = app_current_user_id()
                      AND u.status = 'active'
                      AND (allowed_roles IS NULL OR wm.role = ANY(allowed_roles))
                );
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_is_project_member(
                target_project_id UUID,
                allowed_roles TEXT[] DEFAULT NULL
            )
            RETURNS BOOLEAN
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT EXISTS (
                    SELECT 1
                    FROM project_memberships AS pm
                    JOIN projects AS p ON p.id = pm.project_id
                    JOIN users AS u ON u.id = pm.user_id
                    WHERE pm.project_id = target_project_id
                      AND pm.user_id = app_current_user_id()
                      AND u.status = 'active'
                      AND p.state <> 'deleted'
                      AND (allowed_roles IS NULL OR pm.role = ANY(allowed_roles))
                );
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_is_project_creator_without_members(target_project_id UUID)
            RETURNS BOOLEAN
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT EXISTS (
                    SELECT 1
                    FROM projects AS p
                    JOIN users AS u ON u.id = p.created_by
                    WHERE p.id = target_project_id
                      AND p.created_by = app_current_user_id()
                      AND u.status = 'active'
                      AND p.state = 'active'
                      AND NOT EXISTS (
                          SELECT 1
                          FROM project_memberships AS pm
                          WHERE pm.project_id = p.id
                      )
                );
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_shares_workspace_or_project_with(target_user_id UUID)
            RETURNS BOOLEAN
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT EXISTS (
                    SELECT 1
                    FROM workspace_memberships AS mine
                    JOIN workspace_memberships AS theirs
                      ON mine.workspace_id = theirs.workspace_id
                    WHERE mine.user_id = app_current_user_id()
                      AND theirs.user_id = target_user_id
                )
                OR EXISTS (
                    SELECT 1
                    FROM project_memberships AS mine
                    JOIN project_memberships AS theirs
                      ON mine.project_id = theirs.project_id
                    JOIN projects AS p ON p.id = mine.project_id
                    WHERE mine.user_id = app_current_user_id()
                      AND theirs.user_id = target_user_id
                      AND p.state <> 'deleted'
                );
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION app_resolve_workspace_member_by_username(
                target_workspace_id UUID,
                target_username TEXT
            )
            RETURNS UUID
            LANGUAGE sql
            STABLE
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
                SELECT u.id
                FROM workspace_memberships AS wm
                JOIN users AS u ON u.id = wm.user_id
                WHERE wm.workspace_id = target_workspace_id
                  AND u.username = target_username
                  AND u.status = 'active'
                  AND app_is_workspace_member(target_workspace_id, NULL)
                LIMIT 1;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION register_project_id_once()
            RETURNS TRIGGER
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            BEGIN
                INSERT INTO project_id_registry (project_id)
                VALUES (NEW.id);
                RETURN NEW;
            END;
            $$
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION enforce_project_update_permissions()
            RETURNS TRIGGER
            LANGUAGE plpgsql
            SECURITY DEFINER
            SET search_path = public, pg_temp
            AS $$
            BEGIN
                IF session_user <> (
                    SELECT pg_get_userbyid(c.relowner)
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE c.relname = 'projects' AND n.nspname = 'public'
                ) THEN
                    IF (
                        NEW.id IS DISTINCT FROM OLD.id
                        OR NEW.workspace_id IS DISTINCT FROM OLD.workspace_id
                        OR NEW.slug IS DISTINCT FROM OLD.slug
                        OR NEW.name IS DISTINCT FROM OLD.name
                        OR NEW.state IS DISTINCT FROM OLD.state
                        OR NEW.generation IS DISTINCT FROM OLD.generation
                        OR NEW.created_by IS DISTINCT FROM OLD.created_by
                    ) AND NOT app_is_project_member(OLD.id, ARRAY['owner']) THEN
                        RAISE EXCEPTION 'Only project owners may update project metadata.'
                            USING ERRCODE = '42501';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$
            """
        )
    )

    for signature in (
        "app_current_user_id()",
        "app_authenticate_token(TEXT)",
        "app_is_workspace_member(UUID, TEXT[])",
        "app_is_project_member(UUID, TEXT[])",
        "app_is_project_creator_without_members(UUID)",
        "app_shares_workspace_or_project_with(UUID)",
        "app_resolve_workspace_member_by_username(UUID, TEXT)",
    ):
        _grant_execute(signature, quoted_role)

    op.execute(sa.text("REVOKE ALL ON FUNCTION register_project_id_once() FROM PUBLIC"))
    op.execute(sa.text("REVOKE ALL ON FUNCTION enforce_project_update_permissions() FROM PUBLIC"))

    # 3. Triggers
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_register_project_id
                BEFORE INSERT ON projects
                FOR EACH ROW
                EXECUTE FUNCTION register_project_id_once()
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_enforce_project_update
                BEFORE UPDATE ON projects
                FOR EACH ROW
                EXECUTE FUNCTION enforce_project_update_permissions()
            """
        )
    )

    # 4. Row-Level Security policies
    for table in (
        "users",
        "personal_access_tokens",
        "workspaces",
        "workspace_memberships",
        "project_id_registry",
        "projects",
        "project_memberships",
    ):
        op.execute(sa.text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))

    op.execute(
        sa.text(
            """
            CREATE POLICY users_select_self_or_peers ON users
                FOR SELECT
                USING (
                    id = app_current_user_id()
                    OR app_shares_workspace_or_project_with(id)
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY personal_access_tokens_select_own ON personal_access_tokens
                FOR SELECT
                USING (user_id = app_current_user_id())
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY workspaces_select_member ON workspaces
                FOR SELECT
                USING (app_is_workspace_member(id, NULL))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY workspace_memberships_select_member ON workspace_memberships
                FOR SELECT
                USING (
                    user_id = app_current_user_id()
                    OR app_is_workspace_member(workspace_id, NULL)
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_id_registry_select_member ON project_id_registry
                FOR SELECT
                USING (app_is_project_member(project_id, NULL))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY projects_select_member ON projects
                FOR SELECT
                USING (
                    state <> 'deleted'
                    AND (
                        app_is_project_member(id, NULL)
                        OR app_is_project_creator_without_members(id)
                    )
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY projects_insert_writer ON projects
                FOR INSERT
                WITH CHECK (
                    created_by = app_current_user_id()
                    AND state = 'active'
                    AND generation = 1
                    AND head_rev = 0
                    AND app_is_workspace_member(workspace_id, ARRAY['collaborator', 'owner'])
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY projects_update_writer ON projects
                FOR UPDATE
                USING (app_is_project_member(id, ARRAY['collaborator', 'owner']))
                WITH CHECK (app_is_project_member(id, ARRAY['collaborator', 'owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_memberships_select_member ON project_memberships
                FOR SELECT
                USING (
                    user_id = app_current_user_id()
                    OR app_is_project_member(project_id, NULL)
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_memberships_insert_owner_or_bootstrap ON project_memberships
                FOR INSERT
                WITH CHECK (
                    app_is_project_member(project_id, ARRAY['owner'])
                    OR (
                        user_id = app_current_user_id()
                        AND role = 'owner'
                        AND app_is_project_creator_without_members(project_id)
                    )
                )
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_memberships_update_owner ON project_memberships
                FOR UPDATE
                USING (app_is_project_member(project_id, ARRAY['owner']))
                WITH CHECK (app_is_project_member(project_id, ARRAY['owner']))
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE POLICY project_memberships_delete_owner ON project_memberships
                FOR DELETE
                USING (app_is_project_member(project_id, ARRAY['owner']))
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_enforce_project_update ON projects"))
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_register_project_id ON projects"))

    for table in (
        "project_memberships",
        "projects",
        "project_id_registry",
        "workspace_memberships",
        "workspaces",
        "personal_access_tokens",
        "users",
    ):
        op.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))

    for signature in (
        "enforce_project_update_permissions()",
        "register_project_id_once()",
        "app_resolve_workspace_member_by_username(UUID, TEXT)",
        "app_shares_workspace_or_project_with(UUID)",
        "app_is_project_creator_without_members(UUID)",
        "app_is_project_member(UUID, TEXT[])",
        "app_is_workspace_member(UUID, TEXT[])",
        "app_authenticate_token(TEXT)",
        "app_current_user_id()",
    ):
        op.execute(sa.text(f"DROP FUNCTION IF EXISTS {signature}"))
