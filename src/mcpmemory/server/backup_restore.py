"""Isolated backup restore lifecycle ledger reapplication and purge verification (F12)."""

import uuid
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

LEDGER_SCHEMA_VERSION = 1


def export_lifecycle_ledger(connection: Connection) -> dict[str, Any]:
    """Export project clears/deletes and tombstoned memories for post-restore reapplication."""
    lifecycle_rows = connection.execute(
        text(
            """
            SELECT id, project_id, action, new_generation, actor_id, recorded_at
            FROM project_lifecycle_log
            WHERE action IN ('clear', 'delete')
            ORDER BY recorded_at ASC, id ASC
            """
        )
    ).fetchall()
    lifecycle_events = [
        {
            "id": str(row[0]),
            "project_id": str(row[1]),
            "action": str(row[2]),
            "new_generation": int(row[3]),
            "actor_id": str(row[4]),
            "recorded_at": row[5].isoformat() if hasattr(row[5], "isoformat") else str(row[5]),
        }
        for row in lifecycle_rows
    ]

    deleted_mem_rows = connection.execute(
        text(
            """
            SELECT m.project_id, m.generation, m.id, m.current_version
            FROM memories AS m
            JOIN projects AS p ON p.id = m.project_id
            WHERE m.state = 'deleted'
              AND p.state <> 'deleted'
              AND m.generation = p.generation
            ORDER BY m.project_id ASC, m.generation ASC, m.id ASC
            """
        )
    ).fetchall()
    deleted_memories = [
        {
            "project_id": str(row[0]),
            "generation": int(row[1]),
            "memory_id": str(row[2]),
            "current_version": int(row[3]),
        }
        for row in deleted_mem_rows
    ]

    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "exported_at": datetime.now(tz=UTC).isoformat(),
        "lifecycle_events": lifecycle_events,
        "deleted_memories": deleted_memories,
    }


_PURGE_VERSIONS_BY_PROJECT_SQL = """
UPDATE memory_versions
SET title = NULL, body = NULL, components = '[]'::jsonb,
    task = NULL, branch = NULL, commit_sha = NULL,
    exclusive_key = NULL, source_refs = '[]'::jsonb,
    relation_data = NULL, search_tsv = NULL,
    purged_at = COALESCE(purged_at, now())
WHERE project_id = :pid
"""

_PURGE_VERSIONS_BEFORE_GEN_SQL = """
UPDATE memory_versions
SET title = NULL, body = NULL, components = '[]'::jsonb,
    task = NULL, branch = NULL, commit_sha = NULL,
    exclusive_key = NULL, source_refs = '[]'::jsonb,
    relation_data = NULL, search_tsv = NULL,
    purged_at = COALESCE(purged_at, now())
WHERE project_id = :pid AND generation < :new_gen
"""

_PURGE_VERSIONS_BY_MEMORY_SQL = """
UPDATE memory_versions
SET title = NULL, body = NULL, components = '[]'::jsonb,
    task = NULL, branch = NULL, commit_sha = NULL,
    exclusive_key = NULL, source_refs = '[]'::jsonb,
    relation_data = NULL, search_tsv = NULL,
    purged_at = COALESCE(purged_at, now())
WHERE project_id = :pid AND generation = :gen AND memory_id = :mid
"""


def reapply_lifecycle_ledger(connection: Connection, ledger: dict[str, Any]) -> dict[str, int]:
    """Idempotently reapply project deletes, clears and memory deletions after backup restore."""
    schema_version = ledger.get("schema_version")
    if schema_version != LEDGER_SCHEMA_VERSION:
        msg = f"Unsupported lifecycle ledger schema_version: {schema_version!r}"
        raise ValueError(msg)

    applied_deletes = 0
    applied_clears = 0
    applied_memory_deletes = 0

    for entry in ledger.get("lifecycle_events", []):
        project_id = UUID(str(entry["project_id"]))
        action = str(entry["action"])
        new_generation = int(entry["new_generation"])
        actor_id = UUID(str(entry["actor_id"]))
        entry_id = UUID(str(entry.get("id") or uuid.uuid4()))

        proj_row = connection.execute(
            text("SELECT state, generation FROM projects WHERE id = :pid FOR UPDATE"),
            {"pid": project_id},
        ).fetchone()
        if proj_row is None:
            continue
        current_state = str(proj_row[0])
        current_gen = int(proj_row[1])

        if action == "delete":
            connection.execute(text(_PURGE_VERSIONS_BY_PROJECT_SQL), {"pid": project_id})
            connection.execute(
                text(
                    """
                    UPDATE memories
                    SET state = 'deleted', exclusive_key = NULL, updated_at = now()
                    WHERE project_id = :pid
                      AND (state <> 'deleted' OR exclusive_key IS NOT NULL)
                    """
                ),
                {"pid": project_id},
            )
            connection.execute(
                text(
                    """
                    UPDATE relations
                    SET state = 'deleted', evidence = NULL,
                        purged_at = COALESCE(purged_at, now()), updated_at = now()
                    WHERE project_id = :pid AND state <> 'deleted'
                    """
                ),
                {"pid": project_id},
            )
            connection.execute(
                text(
                    """
                    UPDATE jobs SET status = 'discarded'
                    WHERE project_id = :pid AND status = 'pending'
                    """
                ),
                {"pid": project_id},
            )
            connection.execute(
                text("DELETE FROM memory_embeddings WHERE project_id = :pid"),
                {"pid": project_id},
            )
            connection.execute(
                text("DELETE FROM inbox_notifications WHERE project_id = :pid"),
                {"pid": project_id},
            )
            if current_state != "deleted":
                connection.execute(
                    text(
                        "UPDATE projects SET state = 'deleted', updated_at = now() WHERE id = :pid"
                    ),
                    {"pid": project_id},
                )
            connection.execute(
                text(
                    """
                    INSERT INTO project_lifecycle_log (
                        id, project_id, action, new_generation, actor_id
                    )
                    VALUES (:id, :pid, 'delete', :gen, :actor_id)
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": entry_id,
                    "pid": project_id,
                    "gen": max(current_gen, new_generation),
                    "actor_id": actor_id,
                },
            )
            applied_deletes += 1

        elif action == "clear" and current_gen < new_generation:
            connection.execute(
                text(_PURGE_VERSIONS_BEFORE_GEN_SQL),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    UPDATE memories
                    SET state = 'deleted', exclusive_key = NULL, updated_at = now()
                    WHERE project_id = :pid
                      AND generation < :new_gen
                      AND (state <> 'deleted' OR exclusive_key IS NOT NULL)
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    UPDATE relations
                    SET state = 'deleted', evidence = NULL,
                        purged_at = COALESCE(purged_at, now()), updated_at = now()
                    WHERE project_id = :pid
                      AND generation < :new_gen
                      AND state <> 'deleted'
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    UPDATE jobs SET status = 'discarded'
                    WHERE project_id = :pid
                      AND generation < :new_gen
                      AND status = 'pending'
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    DELETE FROM memory_embeddings
                    WHERE project_id = :pid AND generation < :new_gen
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    DELETE FROM inbox_notifications
                    WHERE project_id = :pid AND generation < :new_gen
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    UPDATE projects
                    SET generation = :new_gen, head_rev = 0, updated_at = now()
                    WHERE id = :pid
                    """
                ),
                {"pid": project_id, "new_gen": new_generation},
            )
            connection.execute(
                text(
                    """
                    INSERT INTO project_lifecycle_log (
                        id, project_id, action, new_generation, actor_id
                    )
                    VALUES (:id, :pid, 'clear', :new_gen, :actor_id)
                    ON CONFLICT (id) DO NOTHING
                    """
                ),
                {
                    "id": entry_id,
                    "pid": project_id,
                    "new_gen": new_generation,
                    "actor_id": actor_id,
                },
            )
            applied_clears += 1

    for item in ledger.get("deleted_memories", []):
        project_id = UUID(str(item["project_id"]))
        generation = int(item["generation"])
        memory_id = UUID(str(item["memory_id"]))

        exists = connection.execute(
            text(
                """
                SELECT 1 FROM memories
                WHERE project_id = :pid AND generation = :gen AND id = :mid
                """
            ),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        ).scalar()
        if exists is None:
            continue

        connection.execute(
            text(_PURGE_VERSIONS_BY_MEMORY_SQL),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        )
        connection.execute(
            text(
                """
                UPDATE memories
                SET state = 'deleted', exclusive_key = NULL, updated_at = now()
                WHERE project_id = :pid AND generation = :gen AND id = :mid
                """
            ),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        )
        connection.execute(
            text(
                """
                UPDATE relations
                SET state = 'deleted', evidence = NULL,
                    purged_at = COALESCE(purged_at, now()), updated_at = now()
                WHERE project_id = :pid
                  AND generation = :gen
                  AND (source_id = :mid OR target_id = :mid)
                  AND state <> 'deleted'
                """
            ),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        )
        connection.execute(
            text(
                """
                DELETE FROM memory_embeddings
                WHERE project_id = :pid AND generation = :gen AND memory_id = :mid
                """
            ),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        )
        connection.execute(
            text(
                """
                UPDATE jobs SET status = 'discarded'
                WHERE project_id = :pid
                  AND generation = :gen
                  AND memory_id = :mid
                  AND status = 'pending'
                """
            ),
            {"pid": project_id, "gen": generation, "mid": memory_id},
        )
        applied_memory_deletes += 1

    return {
        "applied_deletes": applied_deletes,
        "applied_clears": applied_clears,
        "applied_memory_deletes": applied_memory_deletes,
    }


def verify_purged_derivatives(connection: Connection) -> dict[str, int]:
    """Verify zero residual content or stale jobs remain on deleted/cleared records."""
    deleted_memories_with_content = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM memory_versions AS mv
                JOIN memories AS m
                  ON m.project_id = mv.project_id
                 AND m.generation = mv.generation
                 AND m.id = mv.memory_id
                WHERE m.state = 'deleted'
                  AND (
                      mv.title IS NOT NULL
                      OR mv.body IS NOT NULL
                      OR mv.search_tsv IS NOT NULL
                      OR mv.exclusive_key IS NOT NULL
                      OR mv.relation_data IS NOT NULL
                      OR mv.purged_at IS NULL
                  )
                """
            )
        ).scalar_one()
    )
    deleted_projects_with_content = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM memory_versions AS mv
                JOIN projects AS p ON p.id = mv.project_id
                WHERE p.state = 'deleted'
                  AND (
                      mv.title IS NOT NULL
                      OR mv.body IS NOT NULL
                      OR mv.search_tsv IS NOT NULL
                      OR mv.purged_at IS NULL
                  )
                """
            )
        ).scalar_one()
    )
    old_gen_rows_with_content = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM memory_versions AS mv
                JOIN projects AS p ON p.id = mv.project_id
                WHERE mv.generation < p.generation
                  AND (
                      mv.title IS NOT NULL
                      OR mv.body IS NOT NULL
                      OR mv.search_tsv IS NOT NULL
                      OR mv.purged_at IS NULL
                  )
                """
            )
        ).scalar_one()
    )
    deleted_relations_with_evidence = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM relations
                WHERE state = 'deleted'
                  AND (evidence IS NOT NULL OR purged_at IS NULL)
                """
            )
        ).scalar_one()
    )
    stale_pending_jobs = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM jobs AS j
                JOIN projects AS p ON p.id = j.project_id
                LEFT JOIN memories AS m
                  ON m.project_id = j.project_id
                 AND m.generation = j.generation
                 AND m.id = j.memory_id
                WHERE j.status = 'pending'
                  AND (
                      p.state = 'deleted'
                      OR j.generation < p.generation
                      OR m.state = 'deleted'
                  )
                """
            )
        ).scalar_one()
    )
    stale_embeddings = int(
        connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM memory_embeddings AS me
                JOIN projects AS p ON p.id = me.project_id
                LEFT JOIN memories AS m
                  ON m.project_id = me.project_id
                 AND m.generation = me.generation
                 AND m.id = me.memory_id
                WHERE p.state = 'deleted'
                   OR me.generation < p.generation
                   OR m.state = 'deleted'
                   OR me.item_version <> m.current_version
                """
            )
        ).scalar_one()
    )
    return {
        "deleted_memories_with_content": deleted_memories_with_content,
        "deleted_projects_with_content": deleted_projects_with_content,
        "old_gen_rows_with_content": old_gen_rows_with_content,
        "deleted_relations_with_evidence": deleted_relations_with_evidence,
        "stale_pending_jobs": stale_pending_jobs,
        "stale_embeddings": stale_embeddings,
    }
