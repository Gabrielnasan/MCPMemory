"""SQLite parameterized explicit graph queries and unified online/offline graph access."""

from pathlib import Path
from typing import Any
from uuid import UUID

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.store import BindingMode, LocalMemoryStore
from mcpmemory.domain.errors import DomainError, NotFoundError, ValidationDomainError
from mcpmemory.domain.operations import MemoryState
from mcpmemory.graph.models import (
    ImpactedNode,
    ImpactPath,
    ImpactResult,
    ImpactStep,
    RelationRecord,
    RelationState,
    RelationType,
)
from mcpmemory.graph.traversal import traverse_impact


def _row_to_relation(row: Any) -> RelationRecord:
    return RelationRecord(
        relation_id=UUID(str(row["relation_id"])),
        current_version=int(row["current_version"]),
        source_id=UUID(str(row["source_id"])),
        source_version=int(row["source_version"]),
        relation_type=RelationType(str(row["relation_type"])),
        target_id=UUID(str(row["target_id"])),
        target_version=int(row["target_version"]),
        evidence=str(row["evidence"]) if row["evidence"] is not None else None,
        author_username=str(row["author_username"]),
        event_rev=int(row["event_rev"]),
        state=RelationState(str(row["state"])),
        source_title=str(row["source_title"]) if row["source_title"] is not None else None,
        source_type=str(row["source_type"]) if row["source_type"] is not None else None,
        target_title=str(row["target_title"]) if row["target_title"] is not None else None,
        target_type=str(row["target_type"]) if row["target_type"] is not None else None,
    )


def get_local_relations(
    store: LocalMemoryStore,
    *,
    memory_id: UUID,
    direction: str = "both",
    relation_type: str | None = None,
    directory: Path | None = None,
) -> tuple[UUID, int, int, list[RelationRecord]]:
    """Query confirmed active relations from the local SQLite mirror without mutating cursors."""
    if direction not in {"in", "out", "both"}:
        raise ValidationDomainError(
            "invalid_direction",
            "direction deve ser 'in', 'out' ou 'both'.",
        )
    rel_type_filter: str | None = None
    if relation_type is not None and relation_type.strip():
        rel_type_filter = RelationType(relation_type.strip().upper()).value

    binding = store.resolve_binding(directory)
    cursor = store.get_or_init_cursor(binding)
    shared = store.get_shared_memory(binding, memory_id)
    if shared is None or shared.state is MemoryState.DELETED:
        raise NotFoundError(
            "memory_not_found",
            f"Memória ativa não encontrada neste projeto: {memory_id}.",
        )

    rows = store._conn.execute(
        """
        SELECT
            r.relation_id, r.current_version,
            r.source_id, r.source_version, r.relation_type,
            r.target_id, r.target_version, r.evidence,
            r.author_username, r.event_rev, r.state,
            ms.title AS source_title, ms.memory_type AS source_type,
            mt.title AS target_title, mt.memory_type AS target_type
        FROM shared_relations AS r
        JOIN shared_memories AS ms
          ON ms.server_key = r.server_key
         AND ms.account_username = r.account_username
         AND ms.project_id = r.project_id
         AND ms.generation = r.generation
         AND ms.memory_id = r.source_id
         AND ms.state = 'active'
         AND ms.current_version = r.source_version
        JOIN shared_memories AS mt
          ON mt.server_key = r.server_key
         AND mt.account_username = r.account_username
         AND mt.project_id = r.project_id
         AND mt.generation = r.generation
         AND mt.memory_id = r.target_id
         AND mt.state = 'active'
         AND mt.current_version = r.target_version
        WHERE r.server_key = ?
          AND r.account_username = ?
          AND r.project_id = ?
          AND r.generation = ?
          AND r.state = 'active'
          AND (? IS NULL OR r.relation_type = ?)
          AND (
              (? = 'out' AND r.source_id = ?)
              OR (? = 'in' AND r.target_id = ?)
              OR (? = 'both' AND (r.source_id = ? OR r.target_id = ?))
          )
        ORDER BY r.relation_type ASC, r.source_id ASC, r.target_id ASC, r.relation_id ASC
        """,
        (
            binding.server_key,
            binding.account_username,
            str(binding.project_id),
            binding.generation,
            rel_type_filter,
            rel_type_filter,
            direction,
            str(memory_id),
            direction,
            str(memory_id),
            direction,
            str(memory_id),
            str(memory_id),
        ),
    ).fetchall()
    return (
        binding.project_id,
        binding.generation,
        cursor.applied_rev,
        [_row_to_relation(row) for row in rows],
    )


def get_local_impact(
    store: LocalMemoryStore,
    *,
    memory_id: UUID,
    directory: Path | None = None,
) -> ImpactResult:
    """Compute bounded 2-hop inverse impact from the local SQLite mirror without AI."""
    binding = store.resolve_binding(directory)
    cursor = store.get_or_init_cursor(binding)
    shared = store.get_shared_memory(binding, memory_id)
    if shared is None or shared.state is MemoryState.DELETED:
        raise NotFoundError(
            "memory_not_found",
            f"Memória ativa não encontrada neste projeto: {memory_id}.",
        )

    def _load(target_id: UUID, limit: int) -> list[RelationRecord]:
        rows = store._conn.execute(
            """
            SELECT
                r.relation_id, r.current_version,
                r.source_id, r.source_version, r.relation_type,
                r.target_id, r.target_version, r.evidence,
                r.author_username, r.event_rev, r.state,
                ms.title AS source_title, ms.memory_type AS source_type,
                mt.title AS target_title, mt.memory_type AS target_type
            FROM shared_relations AS r
            JOIN shared_memories AS ms
              ON ms.server_key = r.server_key
             AND ms.account_username = r.account_username
             AND ms.project_id = r.project_id
             AND ms.generation = r.generation
             AND ms.memory_id = r.source_id
             AND ms.state = 'active'
             AND ms.current_version = r.source_version
            JOIN shared_memories AS mt
              ON mt.server_key = r.server_key
             AND mt.account_username = r.account_username
             AND mt.project_id = r.project_id
             AND mt.generation = r.generation
             AND mt.memory_id = r.target_id
             AND mt.state = 'active'
             AND mt.current_version = r.target_version
            WHERE r.server_key = ?
              AND r.account_username = ?
              AND r.project_id = ?
              AND r.generation = ?
              AND r.target_id = ?
              AND r.state = 'active'
              AND r.relation_type IN ('DEPENDE_DE', 'TESTA')
            ORDER BY r.relation_type ASC, r.source_id ASC, r.relation_id ASC
            LIMIT ?
            """,
            (
                binding.server_key,
                binding.account_username,
                str(binding.project_id),
                binding.generation,
                str(target_id),
                limit,
            ),
        ).fetchall()
        return [_row_to_relation(row) for row in rows]

    return traverse_impact(
        project_id=binding.project_id,
        generation=binding.generation,
        root_memory_id=memory_id,
        applied_rev=cursor.applied_rev,
        load_incoming_edges=_load,
    )


def get_relations_unified(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None,
    *,
    memory_id: UUID,
    direction: str = "both",
    relation_type: str | None = None,
    directory: Path | None = None,
) -> tuple[str, UUID, int, int, list[RelationRecord]]:
    """Query PostgreSQL relations when online, falling back to local SQLite mirror offline."""
    binding = store.resolve_binding(directory)
    if binding.mode is BindingMode.REMOTE and api_client is not None:
        try:
            raw = api_client.get_relations(
                binding.project_id,
                memory_id,
                direction=direction,
                relation_type=relation_type,
            )
            records = [
                RelationRecord(
                    relation_id=UUID(str(item["relation_id"])),
                    current_version=int(item["current_version"]),
                    source_id=UUID(str(item["source_id"])),
                    source_version=int(item["source_version"]),
                    relation_type=RelationType(str(item["relation_type"])),
                    target_id=UUID(str(item["target_id"])),
                    target_version=int(item["target_version"]),
                    evidence=str(item["evidence"]) if item.get("evidence") is not None else None,
                    author_username=str(item["author_username"]),
                    event_rev=int(item["event_rev"]),
                    state=RelationState(str(item["state"])),
                    source_title=(
                        str(item["source_title"]) if item.get("source_title") is not None else None
                    ),
                    source_type=(
                        str(item["source_type"]) if item.get("source_type") is not None else None
                    ),
                    target_title=(
                        str(item["target_title"]) if item.get("target_title") is not None else None
                    ),
                    target_type=(
                        str(item["target_type"]) if item.get("target_type") is not None else None
                    ),
                )
                for item in raw.get("relations", [])
            ]
            return (
                "server_postgres",
                binding.project_id,
                int(raw["generation"]),
                int(raw["applied_rev"]),
                records,
            )
        except DomainError as exc:
            if exc.code != "network_error":
                raise
    pid, gen, applied_rev, local_records = get_local_relations(
        store,
        memory_id=memory_id,
        direction=direction,
        relation_type=relation_type,
        directory=directory,
    )
    return "local_mirror", pid, gen, applied_rev, local_records


def get_impact_unified(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None,
    *,
    memory_id: UUID,
    directory: Path | None = None,
) -> tuple[str, ImpactResult]:
    """Query PostgreSQL impact when online, falling back to local SQLite mirror offline."""
    binding = store.resolve_binding(directory)
    if binding.mode is BindingMode.REMOTE and api_client is not None:
        try:
            raw = api_client.get_impact(binding.project_id, memory_id)
            nodes = tuple(
                ImpactedNode(
                    memory_id=UUID(str(n["memory_id"])),
                    title=str(n["title"]),
                    memory_type=str(n["type"]),
                    current_version=int(n["current_version"]),
                    min_hops=int(n["min_hops"]),
                    paths=tuple(
                        ImpactPath(
                            steps=tuple(
                                ImpactStep(
                                    relation_id=UUID(str(s["relation_id"])),
                                    relation_type=RelationType(str(s["relation_type"])),
                                    from_id=UUID(str(s["from_id"])),
                                    to_id=UUID(str(s["to_id"])),
                                    to_title=str(s["to_title"]),
                                    to_type=str(s["to_type"]),
                                    to_version=int(s["to_version"]),
                                    evidence=str(s["evidence"]),
                                    event_rev=int(s["event_rev"]),
                                )
                                for s in p.get("steps", [])
                            )
                        )
                        for p in n.get("paths", [])
                    ),
                )
                for n in raw.get("impacted", [])
            )
            return (
                "server_postgres",
                ImpactResult(
                    project_id=UUID(str(raw["project_id"])),
                    generation=int(raw["generation"]),
                    root_memory_id=UUID(str(raw["memory_id"])),
                    max_hops=int(raw["max_hops"]),
                    applied_rev=int(raw["applied_rev"]),
                    truncated=bool(raw["truncated"]),
                    impacted=nodes,
                    message=str(raw["message"]),
                ),
            )
        except DomainError as exc:
            if exc.code != "network_error":
                raise
    return "local_mirror", get_local_impact(store, memory_id=memory_id, directory=directory)
