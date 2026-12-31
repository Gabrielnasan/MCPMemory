"""Idempotent transactional job worker and persistent lightweight inbox notifications (F11)."""

import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.retrieval.embeddings import IdleManagedEmbedder
from mcpmemory.server.repositories.embeddings import upsert_memory_embedding


@dataclass(frozen=True)
class JobRunSummary:
    """Counters returned by one worker drain pass."""

    processed_done: int
    discarded_stale: int
    notifications_created: int
    embeddings_indexed: int = 0


def _index_single_embedding_job(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    memory_id: UUID,
    item_version: int,
    embedder: IdleManagedEmbedder,
) -> bool:
    row = connection.execute(
        text(
            """
            SELECT mv.title, mv.body, mv.components, mv.task, m.state, mv.purged_at
            FROM memories AS m
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = :item_version
            WHERE m.project_id = :project_id
              AND m.generation = :generation
              AND m.id = :memory_id
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "memory_id": memory_id,
            "item_version": item_version,
        },
    ).fetchone()
    if row is None or str(row[4]) != "active" or row[5] is not None:
        return False
    components = " ".join(str(c) for c in row[2]) if isinstance(row[2], list) else ""
    text_blob = f"{row[0] or ''} {components} {row[3] or ''} {row[1] or ''}".strip()
    vector = embedder.embed_texts([text_blob])[0]
    return upsert_memory_embedding(
        connection,
        project_id=project_id,
        generation=generation,
        memory_id=memory_id,
        item_version=item_version,
        spec=embedder.spec,
        vector=vector,
    )


def index_project_embeddings(
    connection: Connection,
    *,
    project_id: UUID,
    embedder: IdleManagedEmbedder,
) -> int:
    """Index all active current-version memories for a single project outside publish locks."""
    rows = connection.execute(
        text(
            """
            SELECT p.generation, m.id, m.current_version, mv.title, mv.body, mv.components, mv.task
            FROM projects AS p
            JOIN memories AS m
              ON m.project_id = p.id
             AND m.generation = p.generation
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = m.current_version
            WHERE p.id = :project_id
              AND p.state <> 'deleted'
              AND m.state = 'active'
              AND mv.purged_at IS NULL
            ORDER BY m.updated_rev ASC, m.id ASC
            """
        ),
        {"project_id": project_id},
    ).fetchall()
    indexed = 0
    for row in rows:
        components = " ".join(str(c) for c in row[5]) if isinstance(row[5], list) else ""
        text_blob = f"{row[3] or ''} {components} {row[6] or ''} {row[4] or ''}".strip()
        vec = embedder.embed_texts([text_blob])[0]
        if upsert_memory_embedding(
            connection,
            project_id=project_id,
            generation=int(row[0]),
            memory_id=UUID(str(row[1])),
            item_version=int(row[2]),
            spec=embedder.spec,
            vector=vec,
        ):
            indexed += 1
    return indexed


def process_pending_jobs(
    connection: Connection,
    *,
    batch_size: int = 50,
    embedder: IdleManagedEmbedder | None = None,
) -> JobRunSummary:
    """Consume pending project jobs idempotently, discarding obsolete generations or deletes."""
    rows = connection.execute(
        text(
            """
            SELECT j.id, j.project_id, j.generation, j.memory_id, j.item_version, j.kind,
                   p.state, p.generation AS current_gen, mv.event_rev
            FROM jobs AS j
            LEFT JOIN projects AS p ON p.id = j.project_id
            LEFT JOIN memory_versions AS mv
              ON mv.project_id = j.project_id
             AND mv.generation = j.generation
             AND mv.memory_id = j.memory_id
             AND mv.version = j.item_version
            WHERE j.status = 'pending'
            ORDER BY j.created_at ASC
            LIMIT :batch_size
            FOR UPDATE OF j SKIP LOCKED
            """
        ),
        {"batch_size": batch_size},
    ).fetchall()

    done_count = 0
    discarded_count = 0
    created_notifications = 0
    embeddings_indexed = 0

    for row in rows:
        job_id = UUID(str(row[0]))
        project_id = UUID(str(row[1]))
        job_gen = int(row[2])
        memory_id = UUID(str(row[3]))
        item_version = int(row[4])
        kind = str(row[5])
        proj_state = str(row[6]) if row[6] is not None else "deleted"
        current_gen = int(row[7]) if row[7] is not None else -1
        event_rev = int(row[8]) if row[8] is not None else None

        if proj_state == "deleted" or job_gen != current_gen or event_rev is None:
            connection.execute(
                text("UPDATE jobs SET status = 'discarded' WHERE id = :job_id"),
                {"job_id": job_id},
            )
            discarded_count += 1
            continue

        if kind == "index_embedding":
            if embedder is None:
                continue
            ok = _index_single_embedding_job(
                connection,
                project_id=project_id,
                generation=job_gen,
                memory_id=memory_id,
                item_version=item_version,
                embedder=embedder,
            )
            if ok:
                embeddings_indexed += 1
                connection.execute(
                    text("UPDATE jobs SET status = 'done' WHERE id = :job_id"),
                    {"job_id": job_id},
                )
                done_count += 1
            else:
                connection.execute(
                    text("UPDATE jobs SET status = 'discarded' WHERE id = :job_id"),
                    {"job_id": job_id},
                )
                discarded_count += 1
            continue

        if kind == "notify_event":
            members = connection.execute(
                text(
                    """
                    SELECT pm.user_id
                    FROM project_memberships AS pm
                    JOIN users AS u ON u.id = pm.user_id
                    WHERE pm.project_id = :project_id AND u.status = 'active'
                    """
                ),
                {"project_id": project_id},
            ).fetchall()
            for member_row in members:
                recipient_id = UUID(str(member_row[0]))
                inserted = connection.execute(
                    text(
                        """
                        INSERT INTO inbox_notifications (
                            id, project_id, generation, rev, recipient_user_id
                        )
                        VALUES (:id, :project_id, :generation, :rev, :recipient_user_id)
                        ON CONFLICT (project_id, generation, rev, recipient_user_id) DO NOTHING
                        """
                    ),
                    {
                        "id": uuid.uuid4(),
                        "project_id": project_id,
                        "generation": job_gen,
                        "rev": event_rev,
                        "recipient_user_id": recipient_id,
                    },
                )
                created_notifications += int(inserted.rowcount or 0)

        connection.execute(
            text("UPDATE jobs SET status = 'done' WHERE id = :job_id"),
            {"job_id": job_id},
        )
        done_count += 1

    return JobRunSummary(
        processed_done=done_count,
        discarded_stale=discarded_count,
        notifications_created=created_notifications,
        embeddings_indexed=embeddings_indexed,
    )


def list_user_inbox(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID | None = None,
    unread_only: bool = True,
) -> list[dict[str, Any]]:
    """Return lightweight revision notifications scoped to the caller's active memberships."""
    rows = connection.execute(
        text(
            """
            SELECT n.id, n.project_id, p.slug, n.generation, n.rev, n.delivered_at, n.created_at
            FROM inbox_notifications AS n
            JOIN projects AS p ON p.id = n.project_id
            WHERE n.recipient_user_id = :user_id
              AND p.state <> 'deleted'
              AND n.generation = p.generation
              AND (CAST(:project_id AS uuid) IS NULL OR n.project_id = CAST(:project_id AS uuid))
              AND (NOT :unread_only OR n.delivered_at IS NULL)
            ORDER BY n.created_at ASC, n.rev ASC
            """
        ),
        {
            "user_id": user_id,
            "project_id": project_id,
            "unread_only": unread_only,
        },
    ).fetchall()
    return [
        {
            "id": str(row[0]),
            "project_id": str(row[1]),
            "project_slug": str(row[2]),
            "generation": int(row[3]),
            "rev": int(row[4]),
            "delivered_at": row[5].isoformat() if row[5] is not None else None,
            "created_at": row[6].isoformat() if hasattr(row[6], "isoformat") else str(row[6]),
        }
        for row in rows
    ]


def ack_user_inbox(
    connection: Connection,
    *,
    user_id: UUID,
    notification_ids: list[UUID],
) -> int:
    """Mark caller-owned inbox notifications as delivered."""
    if not notification_ids:
        return 0
    count = 0
    for nid in notification_ids:
        res = connection.execute(
            text(
                """
                UPDATE inbox_notifications
                SET delivered_at = COALESCE(delivered_at, now())
                WHERE id = :id AND recipient_user_id = :user_id
                """
            ),
            {"id": nid, "user_id": user_id},
        )
        count += int(res.rowcount or 0)
    return count
