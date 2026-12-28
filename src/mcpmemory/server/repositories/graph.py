"""PostgreSQL repository for explicit versioned relations and 2-hop impact traversal."""

from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import NotFoundError, ValidationDomainError
from mcpmemory.graph.models import (
    ImpactResult,
    RelationRecord,
    RelationState,
    RelationType,
)
from mcpmemory.graph.traversal import traverse_impact
from mcpmemory.server.repositories.operations import get_project_status

_RELATIONS_SQL = text(
    """
    SELECT
        r.relation_id, r.current_version,
        r.source_id, r.source_version, r.relation_type,
        r.target_id, r.target_version, r.evidence,
        r.author_username, r.event_rev, r.state,
        ms_v.title AS source_title, ms.memory_type AS source_type,
        mt_v.title AS target_title, mt.memory_type AS target_type
    FROM relations AS r
    JOIN memories AS ms
      ON ms.project_id = r.project_id
     AND ms.generation = r.generation
     AND ms.id = r.source_id
     AND ms.state = 'active'
     AND ms.current_version = r.source_version
    JOIN memory_versions AS ms_v
      ON ms_v.project_id = ms.project_id
     AND ms_v.generation = ms.generation
     AND ms_v.memory_id = ms.id
     AND ms_v.version = ms.current_version
     AND ms_v.purged_at IS NULL
    JOIN memories AS mt
      ON mt.project_id = r.project_id
     AND mt.generation = r.generation
     AND mt.id = r.target_id
     AND mt.state = 'active'
     AND mt.current_version = r.target_version
    JOIN memory_versions AS mt_v
      ON mt_v.project_id = mt.project_id
     AND mt_v.generation = mt.generation
     AND mt_v.memory_id = mt.id
     AND mt_v.version = mt.current_version
     AND mt_v.purged_at IS NULL
    WHERE r.project_id = :project_id
      AND r.generation = :generation
      AND r.state = 'active'
      AND (
          CAST(:relation_type AS text) IS NULL
          OR r.relation_type = CAST(:relation_type AS text)
      )
      AND (
          (:direction = 'out' AND r.source_id = :memory_id)
          OR (:direction = 'in' AND r.target_id = :memory_id)
          OR (:direction = 'both' AND (r.source_id = :memory_id OR r.target_id = :memory_id))
      )
    ORDER BY r.relation_type ASC, r.source_id ASC, r.target_id ASC, r.relation_id ASC
    """
)

_INCOMING_IMPACT_SQL = text(
    """
    SELECT
        r.relation_id, r.current_version,
        r.source_id, r.source_version, r.relation_type,
        r.target_id, r.target_version, r.evidence,
        r.author_username, r.event_rev, r.state,
        ms_v.title AS source_title, ms.memory_type AS source_type,
        mt_v.title AS target_title, mt.memory_type AS target_type
    FROM relations AS r
    JOIN memories AS ms
      ON ms.project_id = r.project_id
     AND ms.generation = r.generation
     AND ms.id = r.source_id
     AND ms.state = 'active'
     AND ms.current_version = r.source_version
    JOIN memory_versions AS ms_v
      ON ms_v.project_id = ms.project_id
     AND ms_v.generation = ms.generation
     AND ms_v.memory_id = ms.id
     AND ms_v.version = ms.current_version
     AND ms_v.purged_at IS NULL
    JOIN memories AS mt
      ON mt.project_id = r.project_id
     AND mt.generation = r.generation
     AND mt.id = r.target_id
     AND mt.state = 'active'
     AND mt.current_version = r.target_version
    JOIN memory_versions AS mt_v
      ON mt_v.project_id = mt.project_id
     AND mt_v.generation = mt.generation
     AND mt_v.memory_id = mt.id
     AND mt_v.version = mt.current_version
     AND mt_v.purged_at IS NULL
    WHERE r.project_id = :project_id
      AND r.generation = :generation
      AND r.target_id = :target_id
      AND r.state = 'active'
      AND r.relation_type IN ('DEPENDE_DE', 'TESTA')
    ORDER BY r.relation_type ASC, r.source_id ASC, r.relation_id ASC
    LIMIT :limit
    """
)


def _row_to_relation(r: Any) -> RelationRecord:
    return RelationRecord(
        relation_id=UUID(str(r[0])),
        current_version=int(r[1]),
        source_id=UUID(str(r[2])),
        source_version=int(r[3]),
        relation_type=RelationType(str(r[4])),
        target_id=UUID(str(r[5])),
        target_version=int(r[6]),
        evidence=str(r[7]) if r[7] is not None else None,
        author_username=str(r[8]),
        event_rev=int(r[9]),
        state=RelationState(str(r[10])),
        source_title=str(r[11]) if r[11] is not None else None,
        source_type=str(r[12]) if r[12] is not None else None,
        target_title=str(r[13]) if r[13] is not None else None,
        target_type=str(r[14]) if r[14] is not None else None,
    )


def _require_active_memory(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    memory_id: UUID,
) -> None:
    row = connection.execute(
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
            "generation": generation,
            "memory_id": memory_id,
        },
    ).fetchone()
    if row is None or str(row[0]) != "active":
        raise NotFoundError("memory_not_found", "Active memory not found in this project.")


def get_relations(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    memory_id: UUID,
    direction: str = "both",
    relation_type: str | None = None,
) -> tuple[int, int, list[RelationRecord]]:
    """Return confirmed active relations verified at both endpoints under RLS."""
    if direction not in {"in", "out", "both"}:
        raise ValidationDomainError(
            "invalid_direction",
            "direction must be one of 'in', 'out', or 'both'.",
        )
    rel_type_filter: str | None = None
    if relation_type is not None and relation_type.strip():
        rel_type_filter = RelationType(relation_type.strip().upper()).value

    status = get_project_status(connection, user_id=user_id, project_id=project_id)
    _require_active_memory(
        connection,
        project_id=project_id,
        generation=status.generation,
        memory_id=memory_id,
    )
    rows = connection.execute(
        _RELATIONS_SQL,
        {
            "project_id": project_id,
            "generation": status.generation,
            "memory_id": memory_id,
            "direction": direction,
            "relation_type": rel_type_filter,
        },
    ).fetchall()
    return status.generation, status.head_rev, [_row_to_relation(row) for row in rows]


def get_impact(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    memory_id: UUID,
) -> ImpactResult:
    """Compute bounded 2-hop inverse impact using parameterized PostgreSQL queries under RLS."""
    status = get_project_status(connection, user_id=user_id, project_id=project_id)
    _require_active_memory(
        connection,
        project_id=project_id,
        generation=status.generation,
        memory_id=memory_id,
    )

    def _load(target_id: UUID, limit: int) -> list[RelationRecord]:
        rows = connection.execute(
            _INCOMING_IMPACT_SQL,
            {
                "project_id": project_id,
                "generation": status.generation,
                "target_id": target_id,
                "limit": limit,
            },
        ).fetchall()
        return [_row_to_relation(row) for row in rows]

    return traverse_impact(
        project_id=project_id,
        generation=status.generation,
        root_memory_id=memory_id,
        applied_rev=status.head_rev,
        load_incoming_edges=_load,
    )
