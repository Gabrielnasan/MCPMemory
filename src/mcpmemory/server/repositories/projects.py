"""PostgreSQL repository helpers for workspaces, projects and memberships."""

import uuid
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

from mcpmemory.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from mcpmemory.domain.models import (
    Project,
    ProjectMember,
    ProjectState,
    Role,
    WorkspaceSummary,
    validate_slug,
    validate_username,
)


def _row_to_project(row: Any) -> Project:
    created_at = row[9]
    updated_at = row[10]
    if not isinstance(created_at, datetime) or not isinstance(updated_at, datetime):
        msg = "Unexpected timestamp type returned by database."
        raise TypeError(msg)
    return Project(
        id=UUID(str(row[0])),
        workspace_id=UUID(str(row[1])),
        workspace_slug=str(row[2]),
        slug=str(row[3]),
        name=str(row[4]),
        state=ProjectState(str(row[5])),
        generation=int(row[6]),
        head_rev=int(row[7]),
        role=Role(str(row[8])),
        created_by=UUID(str(row[11])),
        created_at=created_at,
        updated_at=updated_at,
    )


def list_user_workspaces(connection: Connection, user_id: UUID) -> list[WorkspaceSummary]:
    """List workspaces visible to the authenticated user."""
    rows = connection.execute(
        text(
            """
            SELECT w.id, w.slug, w.name, wm.role
            FROM workspaces AS w
            JOIN workspace_memberships AS wm ON wm.workspace_id = w.id
            WHERE wm.user_id = :user_id
            ORDER BY w.slug ASC
            """
        ),
        {"user_id": user_id},
    ).fetchall()
    return [
        WorkspaceSummary(
            id=UUID(str(row[0])),
            slug=str(row[1]),
            name=str(row[2]),
            role=Role(str(row[3])),
        )
        for row in rows
    ]


def list_projects(
    connection: Connection,
    user_id: UUID,
    workspace_id: UUID | None = None,
) -> list[Project]:
    """List non-deleted projects visible to the authenticated user."""
    query = """
        SELECT
            p.id, p.workspace_id, w.slug, p.slug, p.name, p.state,
            p.generation, p.head_rev, pm.role, p.created_at, p.updated_at, p.created_by
        FROM projects AS p
        JOIN workspaces AS w ON w.id = p.workspace_id
        JOIN project_memberships AS pm ON pm.project_id = p.id
        WHERE pm.user_id = :user_id
          AND p.state <> 'deleted'
    """
    params: dict[str, object] = {"user_id": user_id}
    if workspace_id is not None:
        query += " AND p.workspace_id = :workspace_id"
        params["workspace_id"] = workspace_id
    query += " ORDER BY w.slug ASC, p.slug ASC"

    rows = connection.execute(text(query), params).fetchall()
    return [_row_to_project(row) for row in rows]


def get_project(connection: Connection, user_id: UUID, project_id: UUID) -> Project:
    """Return a single project visible to the authenticated user."""
    row = connection.execute(
        text(
            """
            SELECT
                p.id, p.workspace_id, w.slug, p.slug, p.name, p.state,
                p.generation, p.head_rev, pm.role, p.created_at, p.updated_at, p.created_by
            FROM projects AS p
            JOIN workspaces AS w ON w.id = p.workspace_id
            JOIN project_memberships AS pm ON pm.project_id = p.id
            WHERE p.id = :project_id
              AND pm.user_id = :user_id
              AND p.state <> 'deleted'
            """
        ),
        {"project_id": project_id, "user_id": user_id},
    ).fetchone()
    if row is None:
        raise NotFoundError("project_not_found", "Project not found.")
    return _row_to_project(row)


def _resolve_target_workspace(
    connection: Connection,
    user_id: UUID,
    workspace_id: UUID | None,
) -> WorkspaceSummary:
    if workspace_id is not None:
        row = connection.execute(
            text(
                """
                SELECT w.id, w.slug, w.name, wm.role
                FROM workspaces AS w
                JOIN workspace_memberships AS wm ON wm.workspace_id = w.id
                WHERE w.id = :workspace_id AND wm.user_id = :user_id
                """
            ),
            {"workspace_id": workspace_id, "user_id": user_id},
        ).fetchone()
        if row is None:
            raise NotFoundError("workspace_not_found", "Workspace not found.")
        return WorkspaceSummary(
            id=UUID(str(row[0])),
            slug=str(row[1]),
            name=str(row[2]),
            role=Role(str(row[3])),
        )

    workspaces = list_user_workspaces(connection, user_id)
    if not workspaces:
        raise PermissionDeniedError(
            "no_workspace_membership",
            "User does not belong to any workspace.",
        )
    if len(workspaces) > 1:
        raise ConflictError(
            "workspace_required",
            "User belongs to multiple workspaces; specify workspace_id.",
        )
    return workspaces[0]


def create_project(
    connection: Connection,
    user_id: UUID,
    *,
    slug: str,
    name: str | None = None,
    workspace_id: UUID | None = None,
) -> Project:
    """Create a project with a server-generated UUID and register caller as owner."""
    normalized_slug = validate_slug(slug)
    resolved_name = name.strip() if name is not None and name.strip() else normalized_slug
    workspace = _resolve_target_workspace(connection, user_id, workspace_id)

    if not workspace.role.can_write():
        raise PermissionDeniedError(
            "forbidden",
            "Only workspace collaborators or owners may create projects.",
        )

    project_id = uuid.uuid4()
    try:
        connection.execute(
            text(
                """
                INSERT INTO projects (
                    id, workspace_id, slug, name, state, generation, head_rev, created_by
                )
                VALUES (
                    :id, :workspace_id, :slug, :name, 'active', 1, 0, :created_by
                )
                """
            ),
            {
                "id": project_id,
                "workspace_id": workspace.id,
                "slug": normalized_slug,
                "name": resolved_name,
                "created_by": user_id,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO project_memberships (project_id, user_id, role)
                VALUES (:project_id, :user_id, 'owner')
                """
            ),
            {"project_id": project_id, "user_id": user_id},
        )
    except IntegrityError as exc:
        raise ConflictError(
            "project_exists",
            "An active project with this slug already exists in the workspace.",
        ) from exc

    return get_project(connection, user_id, project_id)


def list_project_members(
    connection: Connection,
    user_id: UUID,
    project_id: UUID,
) -> list[ProjectMember]:
    """List members of a project visible to the authenticated user."""
    get_project(connection, user_id, project_id)
    rows = connection.execute(
        text(
            """
            SELECT pm.project_id, pm.user_id, u.username, u.display_name, pm.role, pm.created_at
            FROM project_memberships AS pm
            JOIN users AS u ON u.id = pm.user_id
            WHERE pm.project_id = :project_id
            ORDER BY u.username ASC
            """
        ),
        {"project_id": project_id},
    ).fetchall()
    return [
        ProjectMember(
            project_id=UUID(str(row[0])),
            user_id=UUID(str(row[1])),
            username=str(row[2]),
            display_name=str(row[3]),
            role=Role(str(row[4])),
            created_at=row[5],
        )
        for row in rows
    ]


def upsert_project_member(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
    username: str,
    role: Role,
) -> ProjectMember:
    """Add or update a project member role, protecting against removing the last owner."""
    normalized_username = validate_username(username)

    # Serialize membership changes using the project row lock order defined in spec section 3.3.
    project_row = connection.execute(
        text(
            """
            SELECT p.id, p.workspace_id, pm.role
            FROM projects AS p
            JOIN project_memberships AS pm ON pm.project_id = p.id
            WHERE p.id = :project_id
              AND pm.user_id = :actor_user_id
              AND p.state <> 'deleted'
            FOR UPDATE OF p
            """
        ),
        {"project_id": project_id, "actor_user_id": actor_user_id},
    ).fetchone()
    if project_row is None:
        raise NotFoundError("project_not_found", "Project not found.")

    actor_role = Role(str(project_row[2]))
    if not actor_role.can_administer():
        raise PermissionDeniedError(
            "forbidden",
            "Only project owners may manage project members.",
        )

    workspace_id = UUID(str(project_row[1]))
    target_user_id_raw = connection.execute(
        text(
            """
            SELECT app_resolve_workspace_member_by_username(:workspace_id, :username)
            """
        ),
        {"workspace_id": workspace_id, "username": normalized_username},
    ).scalar()
    if target_user_id_raw is None:
        raise NotFoundError(
            "user_not_found",
            "Active workspace member with the given username was not found.",
        )
    target_user_id = UUID(str(target_user_id_raw))

    current_role_raw = connection.execute(
        text(
            """
            SELECT role
            FROM project_memberships
            WHERE project_id = :project_id AND user_id = :user_id
            """
        ),
        {"project_id": project_id, "user_id": target_user_id},
    ).scalar()

    if current_role_raw == Role.OWNER.value and role is not Role.OWNER:
        owner_count = int(
            connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM project_memberships
                    WHERE project_id = :project_id AND role = 'owner'
                    """
                ),
                {"project_id": project_id},
            ).scalar_one()
        )
        if owner_count <= 1:
            raise ConflictError("last_owner", "Cannot demote the last owner of the project.")

    connection.execute(
        text(
            """
            INSERT INTO project_memberships (project_id, user_id, role)
            VALUES (:project_id, :user_id, :role)
            ON CONFLICT (project_id, user_id)
            DO UPDATE SET role = EXCLUDED.role
            """
        ),
        {"project_id": project_id, "user_id": target_user_id, "role": role.value},
    )

    member_row = connection.execute(
        text(
            """
            SELECT pm.project_id, pm.user_id, u.username, u.display_name, pm.role, pm.created_at
            FROM project_memberships AS pm
            JOIN users AS u ON u.id = pm.user_id
            WHERE pm.project_id = :project_id AND pm.user_id = :user_id
            """
        ),
        {"project_id": project_id, "user_id": target_user_id},
    ).fetchone()
    if member_row is None:
        raise NotFoundError("member_not_found", "Project member not found.")

    return ProjectMember(
        project_id=UUID(str(member_row[0])),
        user_id=UUID(str(member_row[1])),
        username=str(member_row[2]),
        display_name=str(member_row[3]),
        role=Role(str(member_row[4])),
        created_at=member_row[5],
    )
