"""PostgreSQL repository for project lifecycle administration and member revocation (F11)."""

import uuid
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from mcpmemory.domain.models import ProjectState, Role, validate_username


@dataclass(frozen=True)
class LifecycleActionResult:
    """Outcome of archiving, restoring, clearing or deleting a project."""

    project_id: UUID
    slug: str
    action: str
    state: str
    generation: int
    head_rev: int
    discarded_jobs: int = 0
    purged_versions: int = 0


def _lock_project_as_owner(
    connection: Connection,
    *,
    actor_user_id: UUID,
    project_id: UUID,
) -> tuple[str, str, ProjectState, int, int]:
    row = connection.execute(
        text(
            """
            SELECT p.slug, p.name, p.state, p.generation, p.head_rev, pm.role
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
    if row is None:
        raise NotFoundError("project_not_found", "Project not found.")
    if not Role(str(row[5])).can_administer():
        raise PermissionDeniedError(
            "forbidden",
            "Only project owners may perform lifecycle administration.",
        )
    return str(row[0]), str(row[1]), ProjectState(str(row[2])), int(row[3]), int(row[4])


def _require_confirmation(
    *,
    project_id: UUID,
    slug: str,
    name: str,
    confirm_name: str,
    confirm_project_id: UUID,
    action: str,
) -> None:
    if confirm_project_id != project_id:
        raise ValidationDomainError(
            "confirmation_mismatch",
            f"Confirmation project ID does not match {project_id} for {action}.",
        )
    if confirm_name.strip() not in {slug, name}:
        raise ValidationDomainError(
            "confirmation_mismatch",
            f"Confirmation name must match '{slug}' (or '{name}') for {action}.",
        )


def _record_lifecycle_event(
    connection: Connection,
    *,
    project_id: UUID,
    action: str,
    new_generation: int,
    actor_user_id: UUID,
) -> None:
    connection.execute(
        text(
            """
            INSERT INTO project_lifecycle_log (id, project_id, action, new_generation, actor_id)
            VALUES (:id, :project_id, :action, :new_generation, :actor_id)
            """
        ),
        {
            "id": uuid.uuid4(),
            "project_id": project_id,
            "action": action,
            "new_generation": new_generation,
            "actor_id": actor_user_id,
        },
    )


def archive_project(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
    confirm_name: str,
    confirm_project_id: UUID,
) -> LifecycleActionResult:
    """Archive an active project, blocking new writes while keeping history readable."""
    slug, name, state, gen, head_rev = _lock_project_as_owner(
        connection, actor_user_id=actor_user_id, project_id=project_id
    )
    _require_confirmation(
        project_id=project_id,
        slug=slug,
        name=name,
        confirm_name=confirm_name,
        confirm_project_id=confirm_project_id,
        action="archive",
    )
    if state is ProjectState.ARCHIVED:
        return LifecycleActionResult(
            project_id=project_id,
            slug=slug,
            action="archive",
            state="archived",
            generation=gen,
            head_rev=head_rev,
        )
    connection.execute(
        text("UPDATE projects SET state = 'archived', updated_at = now() WHERE id = :project_id"),
        {"project_id": project_id},
    )
    _record_lifecycle_event(
        connection,
        project_id=project_id,
        action="archive",
        new_generation=gen,
        actor_user_id=actor_user_id,
    )
    return LifecycleActionResult(
        project_id=project_id,
        slug=slug,
        action="archive",
        state="archived",
        generation=gen,
        head_rev=head_rev,
    )


def restore_project(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
) -> LifecycleActionResult:
    """Restore an archived project back to active state."""
    slug, _name, state, gen, head_rev = _lock_project_as_owner(
        connection, actor_user_id=actor_user_id, project_id=project_id
    )
    if state is ProjectState.ACTIVE:
        return LifecycleActionResult(
            project_id=project_id,
            slug=slug,
            action="restore",
            state="active",
            generation=gen,
            head_rev=head_rev,
        )
    connection.execute(
        text("UPDATE projects SET state = 'active', updated_at = now() WHERE id = :project_id"),
        {"project_id": project_id},
    )
    _record_lifecycle_event(
        connection,
        project_id=project_id,
        action="restore",
        new_generation=gen,
        actor_user_id=actor_user_id,
    )
    return LifecycleActionResult(
        project_id=project_id,
        slug=slug,
        action="restore",
        state="active",
        generation=gen,
        head_rev=head_rev,
    )


def _purge_project_content(
    connection: Connection,
    *,
    project_id: UUID,
    up_to_generation: int | None,
) -> tuple[int, int]:
    if up_to_generation is None:
        discarded = int(
            connection.execute(
                text(
                    """
                    UPDATE jobs SET status = 'discarded'
                    WHERE project_id = :project_id AND status = 'pending'
                    """
                ),
                {"project_id": project_id},
            ).rowcount
            or 0
        )
        purged = int(
            connection.execute(
                text(
                    """
                    UPDATE memory_versions
                    SET title = NULL, body = NULL, components = '[]'::jsonb,
                        task = NULL, branch = NULL, commit_sha = NULL,
                        exclusive_key = NULL, source_refs = '[]'::jsonb,
                        relation_data = NULL, search_tsv = NULL,
                        purged_at = COALESCE(purged_at, now())
                    WHERE project_id = :project_id
                    """
                ),
                {"project_id": project_id},
            ).rowcount
            or 0
        )
        connection.execute(
            text(
                """
                UPDATE memories
                SET state = 'deleted', exclusive_key = NULL, updated_at = now()
                WHERE project_id = :project_id
                  AND (state <> 'deleted' OR exclusive_key IS NOT NULL)
                """
            ),
            {"project_id": project_id},
        )
        connection.execute(
            text(
                """
                UPDATE relations
                SET state = 'deleted', evidence = NULL,
                    purged_at = COALESCE(purged_at, now()), updated_at = now()
                WHERE project_id = :project_id AND state <> 'deleted'
                """
            ),
            {"project_id": project_id},
        )
        connection.execute(
            text("DELETE FROM memory_embeddings WHERE project_id = :project_id"),
            {"project_id": project_id},
        )
        connection.execute(
            text("DELETE FROM inbox_notifications WHERE project_id = :project_id"),
            {"project_id": project_id},
        )
        return discarded, purged

    discarded = int(
        connection.execute(
            text(
                """
                UPDATE jobs SET status = 'discarded'
                WHERE project_id = :project_id
                  AND generation <= :gen
                  AND status = 'pending'
                """
            ),
            {"project_id": project_id, "gen": up_to_generation},
        ).rowcount
        or 0
    )
    purged = int(
        connection.execute(
            text(
                """
                UPDATE memory_versions
                SET title = NULL, body = NULL, components = '[]'::jsonb,
                    task = NULL, branch = NULL, commit_sha = NULL,
                    exclusive_key = NULL, source_refs = '[]'::jsonb,
                    relation_data = NULL, search_tsv = NULL,
                    purged_at = COALESCE(purged_at, now())
                WHERE project_id = :project_id AND generation <= :gen
                """
            ),
            {"project_id": project_id, "gen": up_to_generation},
        ).rowcount
        or 0
    )
    connection.execute(
        text(
            """
            UPDATE memories
            SET state = 'deleted', exclusive_key = NULL, updated_at = now()
            WHERE project_id = :project_id
              AND generation <= :gen
              AND (state <> 'deleted' OR exclusive_key IS NOT NULL)
            """
        ),
        {"project_id": project_id, "gen": up_to_generation},
    )
    connection.execute(
        text(
            """
            UPDATE relations
            SET state = 'deleted', evidence = NULL,
                purged_at = COALESCE(purged_at, now()), updated_at = now()
            WHERE project_id = :project_id
              AND generation <= :gen
              AND state <> 'deleted'
            """
        ),
        {"project_id": project_id, "gen": up_to_generation},
    )
    connection.execute(
        text(
            """
            DELETE FROM memory_embeddings
            WHERE project_id = :project_id AND generation <= :gen
            """
        ),
        {"project_id": project_id, "gen": up_to_generation},
    )
    connection.execute(
        text(
            """
            DELETE FROM inbox_notifications
            WHERE project_id = :project_id AND generation <= :gen
            """
        ),
        {"project_id": project_id, "gen": up_to_generation},
    )
    return discarded, purged


def clear_project(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
    confirm_name: str,
    confirm_project_id: UUID,
) -> LifecycleActionResult:
    """Bump generation, reset head_rev to 0, discard old jobs and purge previous generation."""
    slug, name, state, gen, _head_rev = _lock_project_as_owner(
        connection, actor_user_id=actor_user_id, project_id=project_id
    )
    _require_confirmation(
        project_id=project_id,
        slug=slug,
        name=name,
        confirm_name=confirm_name,
        confirm_project_id=confirm_project_id,
        action="clear",
    )
    new_gen = gen + 1
    discarded, purged = _purge_project_content(
        connection, project_id=project_id, up_to_generation=gen
    )
    connection.execute(
        text(
            """
            UPDATE projects
            SET generation = :new_gen, head_rev = 0, updated_at = now()
            WHERE id = :project_id
            """
        ),
        {"new_gen": new_gen, "project_id": project_id},
    )
    _record_lifecycle_event(
        connection,
        project_id=project_id,
        action="clear",
        new_generation=new_gen,
        actor_user_id=actor_user_id,
    )
    return LifecycleActionResult(
        project_id=project_id,
        slug=slug,
        action="clear",
        state=state.value,
        generation=new_gen,
        head_rev=0,
        discarded_jobs=discarded,
        purged_versions=purged,
    )


def delete_project(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
    confirm_name: str,
    confirm_project_id: UUID,
) -> LifecycleActionResult:
    """Soft-delete a project permanently, purging content and keeping its UUID reserved."""
    slug, name, _state, gen, _head_rev = _lock_project_as_owner(
        connection, actor_user_id=actor_user_id, project_id=project_id
    )
    _require_confirmation(
        project_id=project_id,
        slug=slug,
        name=name,
        confirm_name=confirm_name,
        confirm_project_id=confirm_project_id,
        action="delete",
    )
    discarded, purged = _purge_project_content(
        connection, project_id=project_id, up_to_generation=None
    )
    # Audit log must be inserted BEFORE switching state to deleted or via owner membership policy.
    _record_lifecycle_event(
        connection,
        project_id=project_id,
        action="delete",
        new_generation=gen,
        actor_user_id=actor_user_id,
    )
    deleted = bool(
        connection.execute(
            text("SELECT app_soft_delete_project(:project_id)"),
            {"project_id": project_id},
        ).scalar_one()
    )
    if not deleted:
        raise NotFoundError("project_not_found", "Project not found.")
    return LifecycleActionResult(
        project_id=project_id,
        slug=slug,
        action="delete",
        state="deleted",
        generation=gen,
        head_rev=0,
        discarded_jobs=discarded,
        purged_versions=purged,
    )


def remove_project_member(
    connection: Connection,
    actor_user_id: UUID,
    *,
    project_id: UUID,
    username: str,
) -> UUID:
    """Revoke a member's access immediately, protecting against removing the last owner."""
    normalized_username = validate_username(username)
    _lock_project_as_owner(connection, actor_user_id=actor_user_id, project_id=project_id)

    row = connection.execute(
        text(
            """
            SELECT pm.user_id, pm.role
            FROM project_memberships AS pm
            JOIN users AS u ON u.id = pm.user_id
            WHERE pm.project_id = :project_id AND u.username = :username
            """
        ),
        {"project_id": project_id, "username": normalized_username},
    ).fetchone()
    if row is None:
        raise NotFoundError("member_not_found", "Project member not found.")

    target_user_id = UUID(str(row[0]))
    if Role(str(row[1])) is Role.OWNER:
        owner_count = int(
            connection.execute(
                text(
                    """
                    SELECT COUNT(*) FROM project_memberships
                    WHERE project_id = :project_id AND role = 'owner'
                    """
                ),
                {"project_id": project_id},
            ).scalar_one()
        )
        if owner_count <= 1:
            raise ConflictError("last_owner", "Cannot remove the last owner of the project.")

    connection.execute(
        text(
            """
            DELETE FROM inbox_notifications
            WHERE project_id = :project_id AND recipient_user_id = :user_id
            """
        ),
        {"project_id": project_id, "user_id": target_user_id},
    )
    connection.execute(
        text(
            """
            DELETE FROM project_memberships
            WHERE project_id = :project_id AND user_id = :user_id
            """
        ),
        {"project_id": project_id, "user_id": target_user_id},
    )
    return target_user_id
