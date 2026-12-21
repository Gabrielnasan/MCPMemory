"""PostgreSQL repository implementing serialized append-only project operations."""

import json
import uuid
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from mcpmemory.domain.models import ProjectState, Role
from mcpmemory.domain.operations import (
    MemoryEvent,
    OperationKind,
    OperationReceipt,
    ProjectSyncStatus,
    SubmitOperationCommand,
    compute_operation_fingerprint,
)


def _row_to_receipt(row: Any, *, is_replay: bool) -> OperationReceipt:
    return OperationReceipt(
        operation_id=UUID(str(row[0])),
        generation=int(row[1]),
        event_rev=int(row[2]),
        item_version=int(row[3]),
        head_at_commit=int(row[4]),
        previous_head=int(row[5]),
        behind_at_submit=bool(row[6]),
        sync_required=bool(row[7]),
        is_replay=is_replay,
    )


def _parse_components(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, list):
        return tuple(str(item) for item in raw_value)
    if isinstance(raw_value, str):
        parsed = json.loads(raw_value)
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed)
    return ()


def get_project_status(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
) -> ProjectSyncStatus:
    """Return current project revision and generation visible to the member."""
    row = connection.execute(
        text(
            """
            SELECT p.id, p.slug, p.state, p.generation, p.head_rev, pm.role
            FROM projects AS p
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
    return ProjectSyncStatus(
        project_id=UUID(str(row[0])),
        slug=str(row[1]),
        state=str(row[2]),
        generation=int(row[3]),
        head_rev=int(row[4]),
        role=str(row[5]),
    )


def submit_operation(
    connection: Connection,
    *,
    actor_user_id: UUID,
    project_id: UUID,
    command: SubmitOperationCommand,
    actor_username: str | None = None,
) -> OperationReceipt:
    """Atomically validate, serialize, persist and acknowledge an append-only operation."""
    validated = command.validate()
    if validated.kind is not OperationKind.CREATE:
        raise ValidationDomainError(
            "unsupported_operation_kind",
            f"Unsupported operation kind: {validated.kind.value}",
        )
    request_hash = compute_operation_fingerprint(validated)

    # First check membership/role without FOR UPDATE so readers receive 403 rather than
    # being hidden by the projects UPDATE RLS policy, which intentionally excludes readers.
    membership_row = connection.execute(
        text(
            """
            SELECT p.state, pm.role
            FROM projects AS p
            JOIN project_memberships AS pm ON pm.project_id = p.id
            WHERE p.id = :project_id
              AND pm.user_id = :actor_user_id
              AND p.state <> 'deleted'
            """
        ),
        {"project_id": project_id, "actor_user_id": actor_user_id},
    ).fetchone()
    if membership_row is None:
        raise NotFoundError("project_not_found", "Project not found.")

    if not Role(str(membership_row[1])).can_write():
        raise PermissionDeniedError(
            "forbidden",
            "Only collaborators and owners may publish operations.",
        )

    # Lock project row first to serialize revisions strictly per project (spec section 3.3).
    project_row = connection.execute(
        text(
            """
            SELECT p.id, p.state, p.generation, p.head_rev, pm.role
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

    state = ProjectState(str(project_row[1]))
    current_generation = int(project_row[2])
    previous_head = int(project_row[3])
    role = Role(str(project_row[4]))

    if not role.can_write():
        raise PermissionDeniedError(
            "forbidden",
            "Only collaborators and owners may publish operations.",
        )
    if state is not ProjectState.ACTIVE:
        raise ConflictError("project_not_active", "Project is not active for writes.")
    if validated.generation != current_generation:
        raise ConflictError(
            "generation_mismatch",
            "Operation generation does not match current project generation.",
        )

    # Check idempotency receipt BEFORE re-evaluating base_rev (spec section 3.3 step 2).
    existing_receipt = connection.execute(
        text(
            """
            SELECT
                operation_id, generation, event_rev, item_version,
                head_at_commit, previous_head, behind_at_submit, sync_required, request_hash
            FROM receipts
            WHERE project_id = :project_id
              AND generation = :generation
              AND actor_id = :actor_id
              AND operation_id = :operation_id
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "actor_id": actor_user_id,
            "operation_id": validated.operation_id,
        },
    ).fetchone()
    if existing_receipt is not None:
        stored_hash = str(existing_receipt[8]).strip()
        if stored_hash != request_hash:
            raise ConflictError(
                "idempotency_mismatch",
                "Operation ID was already used with different request content.",
            )
        return _row_to_receipt(existing_receipt, is_replay=True)

    if validated.base_rev > previous_head:
        raise ConflictError(
            "invalid_base_rev",
            "base_rev cannot be greater than the project head revision.",
        )

    existing_item = connection.execute(
        text(
            """
            SELECT 1
            FROM memories
            WHERE project_id = :project_id
              AND generation = :generation
              AND id = :memory_id
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "memory_id": validated.memory_id,
        },
    ).scalar()
    if existing_item is not None:
        raise ConflictError(
            "item_exists",
            "A memory with this ID already exists in the current project generation.",
        )

    resolved_actor_username = actor_username
    if resolved_actor_username is None:
        raw_username = connection.execute(
            text("SELECT username FROM users WHERE id = :actor_id"),
            {"actor_id": actor_user_id},
        ).scalar()
        if raw_username is None:
            raise NotFoundError("user_not_found", "Authenticated user not found.")
        resolved_actor_username = str(raw_username)

    event_rev = previous_head + 1
    item_version = 1
    behind_at_submit = validated.base_rev < previous_head
    sync_required = True
    payload = validated.payload

    connection.execute(
        text(
            """
            UPDATE projects
            SET head_rev = :head_rev, updated_at = now()
            WHERE id = :project_id
            """
        ),
        {"project_id": project_id, "head_rev": event_rev},
    )
    connection.execute(
        text(
            """
            INSERT INTO memories (
                project_id, generation, id, current_version, memory_type,
                state, created_by, created_rev, updated_rev
            )
            VALUES (
                :project_id, :generation, :id, :version, :memory_type,
                'active', :created_by, :event_rev, :event_rev
            )
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "id": validated.memory_id,
            "version": item_version,
            "memory_type": payload.memory_type.value,
            "created_by": actor_user_id,
            "event_rev": event_rev,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO memory_versions (
                project_id, generation, memory_id, version, event_rev, author_id,
                memory_type, title, body, components, task, branch, commit_sha
            )
            VALUES (
                :project_id, :generation, :memory_id, :version, :event_rev, :author_id,
                :memory_type, :title, :body, CAST(:components AS jsonb),
                :task, :branch, :commit_sha
            )
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "memory_id": validated.memory_id,
            "version": item_version,
            "event_rev": event_rev,
            "author_id": actor_user_id,
            "memory_type": payload.memory_type.value,
            "title": payload.title,
            "body": payload.body,
            "components": json.dumps(list(payload.components), ensure_ascii=False),
            "task": payload.task,
            "branch": payload.branch,
            "commit_sha": payload.commit,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO events (
                project_id, generation, rev, operation_id, kind, actor_id, actor_username,
                memory_id, item_version, base_rev
            )
            VALUES (
                :project_id, :generation, :rev, :operation_id, :kind, :actor_id, :actor_username,
                :memory_id, :item_version, :base_rev
            )
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "rev": event_rev,
            "operation_id": validated.operation_id,
            "kind": validated.kind.value,
            "actor_id": actor_user_id,
            "actor_username": resolved_actor_username,
            "memory_id": validated.memory_id,
            "item_version": item_version,
            "base_rev": validated.base_rev,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO receipts (
                project_id, generation, actor_id, operation_id, request_hash,
                event_rev, item_version, head_at_commit, previous_head,
                behind_at_submit, sync_required
            )
            VALUES (
                :project_id, :generation, :actor_id, :operation_id, :request_hash,
                :event_rev, :item_version, :head_at_commit, :previous_head,
                :behind_at_submit, :sync_required
            )
            """
        ),
        {
            "project_id": project_id,
            "generation": current_generation,
            "actor_id": actor_user_id,
            "operation_id": validated.operation_id,
            "request_hash": request_hash,
            "event_rev": event_rev,
            "item_version": item_version,
            "head_at_commit": event_rev,
            "previous_head": previous_head,
            "behind_at_submit": behind_at_submit,
            "sync_required": sync_required,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO jobs (
                id, project_id, generation, memory_id, item_version, kind, status
            )
            VALUES (
                :id, :project_id, :generation, :memory_id, :item_version, 'notify_event', 'pending'
            )
            """
        ),
        {
            "id": uuid.uuid4(),
            "project_id": project_id,
            "generation": current_generation,
            "memory_id": validated.memory_id,
            "item_version": item_version,
        },
    )

    return OperationReceipt(
        operation_id=validated.operation_id,
        generation=current_generation,
        event_rev=event_rev,
        item_version=item_version,
        head_at_commit=event_rev,
        previous_head=previous_head,
        behind_at_submit=behind_at_submit,
        sync_required=sync_required,
        is_replay=False,
    )


def list_events(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    generation: int,
    after: int,
    until: int | None,
    limit: int,
) -> tuple[list[MemoryEvent], int, int, bool]:
    """Return ordered events in the half-open interval (after, until], including caller's own."""
    status = get_project_status(connection, user_id=user_id, project_id=project_id)
    if generation != status.generation:
        raise ConflictError(
            "generation_mismatch",
            "Requested generation does not match current project generation.",
        )
    resolved_until = status.head_rev if until is None else until
    if after < 0 or resolved_until < after:
        raise ValidationDomainError(
            "invalid_range",
            "Event range must satisfy 0 <= after <= until.",
        )
    if resolved_until > status.head_rev:
        raise ConflictError(
            "invalid_range",
            "Requested upper bound exceeds current project head revision.",
        )
    if limit < 1 or limit > 500:
        raise ValidationDomainError(
            "invalid_limit",
            "Page limit must be between 1 and 500.",
        )

    rows = connection.execute(
        text(
            """
            SELECT
                e.rev, e.generation, e.operation_id, e.kind, e.actor_id, e.actor_username,
                e.memory_id, e.item_version, e.base_rev,
                mv.memory_type, mv.title, mv.body, mv.components,
                mv.task, mv.branch, mv.commit_sha, mv.purged_at, e.created_at
            FROM events AS e
            JOIN memory_versions AS mv
              ON mv.project_id = e.project_id
             AND mv.generation = e.generation
             AND mv.memory_id = e.memory_id
             AND mv.version = e.item_version
            WHERE e.project_id = :project_id
              AND e.generation = :generation
              AND e.rev > :after
              AND e.rev <= :until
            ORDER BY e.rev ASC
            LIMIT :fetch_limit
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "after": after,
            "until": resolved_until,
            "fetch_limit": limit + 1,
        },
    ).fetchall()

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    events: list[MemoryEvent] = []
    for row in page_rows:
        created_at = row[17]
        if not isinstance(created_at, datetime):
            msg = "Unexpected event timestamp returned by database."
            raise TypeError(msg)
        purged_raw = row[16]
        purged_at = purged_raw if isinstance(purged_raw, datetime) else None
        events.append(
            MemoryEvent(
                rev=int(row[0]),
                generation=int(row[1]),
                operation_id=UUID(str(row[2])),
                kind=str(row[3]),
                actor_id=UUID(str(row[4])),
                actor_username=str(row[5]),
                memory_id=UUID(str(row[6])),
                item_version=int(row[7]),
                base_rev=int(row[8]),
                memory_type=str(row[9]),
                title=str(row[10]) if row[10] is not None else None,
                body=str(row[11]) if row[11] is not None else None,
                components=_parse_components(row[12]),
                task=str(row[13]) if row[13] is not None else None,
                branch=str(row[14]) if row[14] is not None else None,
                commit=str(row[15]) if row[15] is not None else None,
                purged_at=purged_at,
                created_at=created_at,
            )
        )

    next_after = events[-1].rev if events else after
    return events, resolved_until, next_after, has_more
