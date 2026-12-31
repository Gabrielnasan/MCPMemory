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
    MemoryDetail,
    MemoryEvent,
    MemoryPayload,
    MemoryState,
    MemoryType,
    OperationKind,
    OperationReceipt,
    ProjectSyncStatus,
    SubmitOperationCommand,
    compute_operation_fingerprint,
)
from mcpmemory.graph.models import RelationPayload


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


def _parse_string_list(raw_value: Any) -> tuple[str, ...]:
    if isinstance(raw_value, list):
        return tuple(str(item) for item in raw_value)
    if isinstance(raw_value, str):
        parsed = json.loads(raw_value)
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed)
    return ()


def _parse_relation_data(raw_value: Any) -> RelationPayload | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, dict):
        return RelationPayload.from_dict(raw_value)
    if isinstance(raw_value, str):
        parsed = json.loads(raw_value)
        if isinstance(parsed, dict):
            return RelationPayload.from_dict(parsed)
    return None


def _validate_and_upsert_relation(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    relation_id: UUID,
    item_version: int,
    event_rev: int,
    actor_user_id: UUID,
    actor_username: str,
    relation: RelationPayload,
    is_update: bool,
) -> None:
    norm = relation.normalized()
    for label, endpoint_id, expected_ver in (
        ("source_id", norm.source_id, norm.source_version),
        ("target_id", norm.target_id, norm.target_version),
    ):
        ep = connection.execute(
            text(
                """
                SELECT current_version, state, memory_type
                FROM memories
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND id = :endpoint_id
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "endpoint_id": endpoint_id,
            },
        ).fetchone()
        if ep is None or str(ep[1]) != "active" or str(ep[2]) == MemoryType.RELATION.value:
            raise ConflictError(
                "invalid_relation_endpoint",
                f"{label} ({endpoint_id}) must reference an active non-relation memory "
                "in the same project and generation.",
            )
        actual_ver = int(ep[0])
        if actual_ver != expected_ver:
            raise ConflictError(
                "endpoint_version_mismatch",
                f"{label} ({endpoint_id}) expected version {expected_ver}, "
                f"but current version is {actual_ver}.",
            )

    dup = connection.execute(
        text(
            """
            SELECT relation_id
            FROM relations
            WHERE project_id = :project_id
              AND generation = :generation
              AND source_id = :source_id
              AND relation_type = :relation_type
              AND target_id = :target_id
              AND state IN ('active', 'needs_revalidation')
              AND (NOT :is_update OR relation_id <> :relation_id)
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "source_id": norm.source_id,
            "relation_type": norm.relation_type.value,
            "target_id": norm.target_id,
            "is_update": is_update,
            "relation_id": relation_id,
        },
    ).fetchone()
    if dup is not None:
        raise ConflictError(
            "duplicate_relation",
            f"An active or pending relation {norm.source_id} -[{norm.relation_type.value}]-> "
            f"{norm.target_id} already exists ({dup[0]}).",
        )

    connection.execute(
        text(
            """
            INSERT INTO relations (
                project_id, generation, relation_id, current_version,
                source_id, source_version, relation_type, target_id, target_version,
                evidence, author_id, author_username, event_rev, state, purged_at
            )
            VALUES (
                :project_id, :generation, :relation_id, :current_version,
                :source_id, :source_version, :relation_type, :target_id, :target_version,
                :evidence, :author_id, :author_username, :event_rev, 'active', NULL
            )
            ON CONFLICT (project_id, generation, relation_id) DO UPDATE SET
                current_version = excluded.current_version,
                source_id = excluded.source_id,
                source_version = excluded.source_version,
                relation_type = excluded.relation_type,
                target_id = excluded.target_id,
                target_version = excluded.target_version,
                evidence = excluded.evidence,
                author_id = excluded.author_id,
                author_username = excluded.author_username,
                event_rev = excluded.event_rev,
                state = 'active',
                purged_at = NULL,
                updated_at = now()
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "relation_id": relation_id,
            "current_version": item_version,
            "source_id": norm.source_id,
            "source_version": norm.source_version,
            "relation_type": norm.relation_type.value,
            "target_id": norm.target_id,
            "target_version": norm.target_version,
            "evidence": norm.evidence,
            "author_id": actor_user_id,
            "author_username": actor_username,
            "event_rev": event_rev,
        },
    )


def _check_exclusive_key_available(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    exclusive_key: str,
    exclude_memory_id: UUID | None = None,
) -> None:
    if exclude_memory_id is None:
        occupant = connection.execute(
            text(
                """
                SELECT id, current_version
                FROM memories
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND state = 'active'
                  AND exclusive_key = :exclusive_key
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "exclusive_key": exclusive_key,
            },
        ).fetchone()
    else:
        occupant = connection.execute(
            text(
                """
                SELECT id, current_version
                FROM memories
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND state = 'active'
                  AND exclusive_key = :exclusive_key
                  AND id <> :exclude_memory_id
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "exclusive_key": exclusive_key,
                "exclude_memory_id": exclude_memory_id,
            },
        ).fetchone()
    if occupant is not None:
        raise ConflictError(
            "key_conflict",
            f"Exclusive key '{exclusive_key}' is already occupied by active memory "
            f"{occupant[0]} (version {occupant[1]}).",
        )


def _insert_version_event_receipt_jobs(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    actor_user_id: UUID,
    actor_username: str,
    command: SubmitOperationCommand,
    request_hash: str,
    event_rev: int,
    previous_head: int,
    item_version: int,
    behind_at_submit: bool,
    sync_required: bool,
    memory_type: str,
    payload: MemoryPayload | None,
    is_tombstone: bool,
) -> None:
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

    if is_tombstone:
        connection.execute(
            text(
                """
                INSERT INTO memory_versions (
                    project_id, generation, memory_id, version, event_rev, author_id,
                    memory_type, title, body, components, task, branch, commit_sha,
                    exclusive_key, source_refs, relation_data, search_tsv, purged_at
                )
                VALUES (
                    :project_id, :generation, :memory_id, :version, :event_rev, :author_id,
                    :memory_type, NULL, NULL, '[]'::jsonb, NULL, NULL, NULL,
                    NULL, '[]'::jsonb, NULL, NULL, now()
                )
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "memory_id": command.memory_id,
                "version": item_version,
                "event_rev": event_rev,
                "author_id": actor_user_id,
                "memory_type": memory_type,
            },
        )
    else:
        if payload is None:
            raise ValidationDomainError("invalid_payload", "payload is required.")
        connection.execute(
            text(
                """
                INSERT INTO memory_versions (
                    project_id, generation, memory_id, version, event_rev, author_id,
                    memory_type, title, body, components, task, branch, commit_sha,
                    exclusive_key, source_refs, relation_data, search_tsv
                )
                VALUES (
                    :project_id, :generation, :memory_id, :version, :event_rev, :author_id,
                    :memory_type, :title, :body, CAST(:components AS jsonb),
                    :task, :branch, :commit_sha, :exclusive_key, CAST(:source_refs AS jsonb),
                    CAST(:relation_data AS jsonb),
                    setweight(to_tsvector('simple', COALESCE(:title, '')), 'A')
                    || setweight(
                        to_tsvector(
                            'simple',
                            COALESCE(:components_text, '') || ' ' || COALESCE(:task, '')
                        ),
                        'B'
                    )
                    || setweight(to_tsvector('simple', COALESCE(:body, '')), 'C')
                )
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "memory_id": command.memory_id,
                "version": item_version,
                "event_rev": event_rev,
                "author_id": actor_user_id,
                "memory_type": payload.memory_type.value,
                "title": payload.title,
                "body": payload.body,
                "components": json.dumps(list(payload.components), ensure_ascii=False),
                "components_text": " ".join(payload.components),
                "task": payload.task,
                "branch": payload.branch,
                "commit_sha": payload.commit,
                "exclusive_key": payload.exclusive_key,
                "source_refs": json.dumps(list(payload.source_refs), ensure_ascii=False),
                "relation_data": (
                    json.dumps(payload.relation.to_canonical_dict(), ensure_ascii=False)
                    if payload.relation is not None
                    else None
                ),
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
            "generation": generation,
            "rev": event_rev,
            "operation_id": command.operation_id,
            "kind": command.kind.value,
            "actor_id": actor_user_id,
            "actor_username": actor_username,
            "memory_id": command.memory_id,
            "item_version": item_version,
            "base_rev": command.base_rev,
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
            "generation": generation,
            "actor_id": actor_user_id,
            "operation_id": command.operation_id,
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
            "generation": generation,
            "memory_id": command.memory_id,
            "item_version": item_version,
        },
    )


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
    """Atomically validate, serialize, persist and acknowledge a create, update or delete op."""
    validated = command.validate()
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

    # Check idempotency receipt BEFORE re-evaluating base_rev/version (spec section 3.3 step 2).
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
    sync_required = True

    if validated.kind is OperationKind.CREATE:
        payload = validated.payload
        if payload is None:
            raise ValidationDomainError("invalid_payload", "payload is required.")
        existing_item = connection.execute(
            text(
                """
                SELECT state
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
        ).fetchone()
        if existing_item is not None:
            if str(existing_item[0]) == MemoryState.DELETED.value:
                raise ConflictError(
                    "item_deleted",
                    "A deleted memory ID cannot be reused in the same project generation.",
                )
            raise ConflictError(
                "item_exists",
                "A memory with this ID already exists in the current project generation.",
            )
        if payload.exclusive_key is not None:
            _check_exclusive_key_available(
                connection,
                project_id=project_id,
                generation=current_generation,
                exclusive_key=payload.exclusive_key,
            )

        item_version = 1
        behind_at_submit = validated.base_rev < previous_head
        if payload.memory_type is MemoryType.RELATION and validated.base_rev != previous_head:
            raise ConflictError(
                "stale_base",
                f"Relation create requires current project head {previous_head} "
                f"(received base_rev {validated.base_rev}).",
            )
        connection.execute(
            text(
                """
                INSERT INTO memories (
                    project_id, generation, id, current_version, memory_type,
                    exclusive_key, state, created_by, created_rev, updated_rev
                )
                VALUES (
                    :project_id, :generation, :id, :version, :memory_type,
                    :exclusive_key, 'active', :created_by, :event_rev, :event_rev
                )
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "id": validated.memory_id,
                "version": item_version,
                "memory_type": payload.memory_type.value,
                "exclusive_key": payload.exclusive_key,
                "created_by": actor_user_id,
                "event_rev": event_rev,
            },
        )
        if payload.memory_type is MemoryType.RELATION and payload.relation is not None:
            _validate_and_upsert_relation(
                connection,
                project_id=project_id,
                generation=current_generation,
                relation_id=validated.memory_id,
                item_version=item_version,
                event_rev=event_rev,
                actor_user_id=actor_user_id,
                actor_username=resolved_actor_username,
                relation=payload.relation,
                is_update=False,
            )
        _insert_version_event_receipt_jobs(
            connection,
            project_id=project_id,
            generation=current_generation,
            actor_user_id=actor_user_id,
            actor_username=resolved_actor_username,
            command=validated,
            request_hash=request_hash,
            event_rev=event_rev,
            previous_head=previous_head,
            item_version=item_version,
            behind_at_submit=behind_at_submit,
            sync_required=sync_required,
            memory_type=payload.memory_type.value,
            payload=payload,
            is_tombstone=False,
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

    # UPDATE and DELETE share existence, ownership/owner-moderation, version and stale-base checks.
    existing_row = connection.execute(
        text(
            """
            SELECT current_version, state, created_by, memory_type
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
    ).fetchone()
    if existing_row is None:
        raise NotFoundError("memory_not_found", "Memory not found in this project generation.")

    current_version = int(existing_row[0])
    item_state = MemoryState(str(existing_row[1]))
    created_by = UUID(str(existing_row[2]))
    existing_memory_type = str(existing_row[3])

    if role is not Role.OWNER and created_by != actor_user_id:
        raise PermissionDeniedError(
            "forbidden_not_author",
            "Collaborators may only revise or delete their own memories; "
            "owners may moderate any memory.",
        )
    if item_state is MemoryState.DELETED:
        raise ConflictError(
            "item_deleted",
            "Memory has already been deleted in this project generation.",
        )
    if validated.expected_version != current_version:
        raise ConflictError(
            "version_conflict",
            f"Expected version {validated.expected_version} does not match "
            f"current version {current_version}.",
        )
    if validated.base_rev != previous_head:
        raise ConflictError(
            "stale_base",
            f"{validated.kind.value.title()} requires current project head "
            f"{previous_head} (received base_rev {validated.base_rev}).",
        )

    item_version = current_version + 1
    behind_at_submit = False

    if validated.kind is OperationKind.UPDATE:
        payload = validated.payload
        if payload is None:
            raise ValidationDomainError("invalid_payload", "payload is required.")
        if payload.exclusive_key is not None:
            _check_exclusive_key_available(
                connection,
                project_id=project_id,
                generation=current_generation,
                exclusive_key=payload.exclusive_key,
                exclude_memory_id=validated.memory_id,
            )
        connection.execute(
            text(
                """
                UPDATE memories
                SET current_version = :version,
                    memory_type = :memory_type,
                    exclusive_key = :exclusive_key,
                    updated_rev = :event_rev,
                    updated_at = now()
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND id = :memory_id
                """
            ),
            {
                "version": item_version,
                "memory_type": payload.memory_type.value,
                "exclusive_key": payload.exclusive_key,
                "event_rev": event_rev,
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        connection.execute(
            text(
                """
                DELETE FROM memory_embeddings
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'discarded'
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                  AND status = 'pending'
                  AND kind <> 'notify_event'
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        if payload.memory_type is MemoryType.RELATION and payload.relation is not None:
            _validate_and_upsert_relation(
                connection,
                project_id=project_id,
                generation=current_generation,
                relation_id=validated.memory_id,
                item_version=item_version,
                event_rev=event_rev,
                actor_user_id=actor_user_id,
                actor_username=resolved_actor_username,
                relation=payload.relation,
                is_update=True,
            )
        else:
            connection.execute(
                text(
                    """
                    UPDATE relations
                    SET state = 'needs_revalidation', updated_at = now()
                    WHERE project_id = :project_id
                      AND generation = :generation
                      AND state = 'active'
                      AND (source_id = :memory_id OR target_id = :memory_id)
                    """
                ),
                {
                    "project_id": project_id,
                    "generation": current_generation,
                    "memory_id": validated.memory_id,
                },
            )
        _insert_version_event_receipt_jobs(
            connection,
            project_id=project_id,
            generation=current_generation,
            actor_user_id=actor_user_id,
            actor_username=resolved_actor_username,
            command=validated,
            request_hash=request_hash,
            event_rev=event_rev,
            previous_head=previous_head,
            item_version=item_version,
            behind_at_submit=behind_at_submit,
            sync_required=sync_required,
            memory_type=payload.memory_type.value,
            payload=payload,
            is_tombstone=False,
        )
    else:
        # DELETE: tombstone projection + purge ALL earlier versions in the same transaction.
        connection.execute(
            text(
                """
                UPDATE memories
                SET current_version = :version,
                    state = 'deleted',
                    exclusive_key = NULL,
                    updated_rev = :event_rev,
                    updated_at = now()
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND id = :memory_id
                """
            ),
            {
                "version": item_version,
                "event_rev": event_rev,
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        connection.execute(
            text(
                """
                UPDATE memory_versions
                SET title = NULL,
                    body = NULL,
                    components = '[]'::jsonb,
                    task = NULL,
                    branch = NULL,
                    commit_sha = NULL,
                    exclusive_key = NULL,
                    source_refs = '[]'::jsonb,
                    relation_data = NULL,
                    search_tsv = NULL,
                    purged_at = COALESCE(purged_at, now())
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        connection.execute(
            text(
                """
                DELETE FROM memory_embeddings
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        if existing_memory_type == MemoryType.RELATION.value:
            connection.execute(
                text(
                    """
                    UPDATE relations
                    SET state = 'deleted',
                        evidence = NULL,
                        current_version = :version,
                        event_rev = :event_rev,
                        purged_at = COALESCE(purged_at, now()),
                        updated_at = now()
                    WHERE project_id = :project_id
                      AND generation = :generation
                      AND relation_id = :memory_id
                    """
                ),
                {
                    "version": item_version,
                    "event_rev": event_rev,
                    "project_id": project_id,
                    "generation": current_generation,
                    "memory_id": validated.memory_id,
                },
            )
        else:
            incident_rows = connection.execute(
                text(
                    """
                    UPDATE relations
                    SET state = 'deleted',
                        evidence = NULL,
                        purged_at = COALESCE(purged_at, now()),
                        updated_at = now()
                    WHERE project_id = :project_id
                      AND generation = :generation
                      AND state <> 'deleted'
                      AND (source_id = :memory_id OR target_id = :memory_id)
                    RETURNING relation_id
                    """
                ),
                {
                    "project_id": project_id,
                    "generation": current_generation,
                    "memory_id": validated.memory_id,
                },
            ).fetchall()
            for inc in incident_rows:
                rel_mid = UUID(str(inc[0]))
                connection.execute(
                    text(
                        """
                        UPDATE memories
                        SET state = 'deleted', exclusive_key = NULL, updated_at = now()
                        WHERE project_id = :project_id
                          AND generation = :generation
                          AND id = :rel_mid
                        """
                    ),
                    {
                        "project_id": project_id,
                        "generation": current_generation,
                        "rel_mid": rel_mid,
                    },
                )
                connection.execute(
                    text(
                        """
                        UPDATE memory_versions
                        SET title = NULL,
                            body = NULL,
                            components = '[]'::jsonb,
                            task = NULL,
                            branch = NULL,
                            commit_sha = NULL,
                            exclusive_key = NULL,
                            source_refs = '[]'::jsonb,
                            relation_data = NULL,
                            search_tsv = NULL,
                            purged_at = COALESCE(purged_at, now())
                        WHERE project_id = :project_id
                          AND generation = :generation
                          AND memory_id = :rel_mid
                        """
                    ),
                    {
                        "project_id": project_id,
                        "generation": current_generation,
                        "rel_mid": rel_mid,
                    },
                )
        connection.execute(
            text(
                """
                UPDATE jobs
                SET status = 'discarded'
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                  AND status = 'pending'
                  AND kind <> 'notify_event'
                """
            ),
            {
                "project_id": project_id,
                "generation": current_generation,
                "memory_id": validated.memory_id,
            },
        )
        _insert_version_event_receipt_jobs(
            connection,
            project_id=project_id,
            generation=current_generation,
            actor_user_id=actor_user_id,
            actor_username=resolved_actor_username,
            command=validated,
            request_hash=request_hash,
            event_rev=event_rev,
            previous_head=previous_head,
            item_version=item_version,
            behind_at_submit=behind_at_submit,
            sync_required=sync_required,
            memory_type=existing_memory_type,
            payload=None,
            is_tombstone=True,
        )
        connection.execute(
            text(
                """
                INSERT INTO jobs (
                    id, project_id, generation, memory_id, item_version, kind, status
                )
                VALUES (
                    :id, :project_id, :generation, :memory_id, :item_version,
                    'purge_memory', 'pending'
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


def get_memory(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    memory_id: UUID,
) -> MemoryDetail:
    """Fetch the current versioned projection of a single memory visible to the caller."""
    status = get_project_status(connection, user_id=user_id, project_id=project_id)
    row = connection.execute(
        text(
            """
            SELECT
                m.project_id, m.generation, m.id, m.current_version, m.state, m.memory_type,
                m.exclusive_key, m.created_by, e.actor_username, m.created_rev, m.updated_rev,
                mv.title, mv.body, mv.components, mv.task, mv.branch, mv.commit_sha,
                mv.source_refs, mv.purged_at, m.created_at, m.updated_at, mv.relation_data
            FROM memories AS m
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = m.current_version
            JOIN events AS e
              ON e.project_id = m.project_id
             AND e.generation = m.generation
             AND e.rev = m.updated_rev
            WHERE m.project_id = :project_id
              AND m.generation = :generation
              AND m.id = :memory_id
            """
        ),
        {
            "project_id": project_id,
            "generation": status.generation,
            "memory_id": memory_id,
        },
    ).fetchone()
    if row is None:
        raise NotFoundError("memory_not_found", "Memory not found.")
    created_at = row[19]
    updated_at = row[20]
    if not isinstance(created_at, datetime) or not isinstance(updated_at, datetime):
        msg = "Unexpected memory timestamp returned by database."
        raise TypeError(msg)
    purged_raw = row[18]
    return MemoryDetail(
        project_id=UUID(str(row[0])),
        generation=int(row[1]),
        memory_id=UUID(str(row[2])),
        current_version=int(row[3]),
        state=MemoryState(str(row[4])),
        memory_type=str(row[5]),
        exclusive_key=str(row[6]) if row[6] is not None else None,
        created_by=UUID(str(row[7])),
        author_username=str(row[8]),
        created_rev=int(row[9]),
        updated_rev=int(row[10]),
        title=str(row[11]) if row[11] is not None else None,
        body=str(row[12]) if row[12] is not None else None,
        components=_parse_string_list(row[13]),
        task=str(row[14]) if row[14] is not None else None,
        branch=str(row[15]) if row[15] is not None else None,
        commit=str(row[16]) if row[16] is not None else None,
        source_refs=_parse_string_list(row[17]),
        purged_at=purged_raw if isinstance(purged_raw, datetime) else None,
        created_at=created_at,
        updated_at=updated_at,
        relation=_parse_relation_data(row[21]),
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
                mv.task, mv.branch, mv.commit_sha, mv.purged_at, e.created_at,
                mv.exclusive_key, mv.source_refs, mv.relation_data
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
                components=_parse_string_list(row[12]),
                task=str(row[13]) if row[13] is not None else None,
                branch=str(row[14]) if row[14] is not None else None,
                commit=str(row[15]) if row[15] is not None else None,
                purged_at=purged_at,
                created_at=created_at,
                exclusive_key=str(row[18]) if row[18] is not None else None,
                source_refs=_parse_string_list(row[19]),
                relation=_parse_relation_data(row[20]),
            )
        )

    next_after = events[-1].rev if events else after
    return events, resolved_until, next_after, has_more
