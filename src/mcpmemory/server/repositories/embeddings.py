"""Optional PostgreSQL embedding storage, invalidation and hybrid RRF search (F13).

Uses standard `DOUBLE PRECISION[]` so default `postgres:17-alpine` works without `pgvector`.
Optional `compose.pgvector.yaml` enables the `pgvector` extension when desired.
"""

import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import NotFoundError, ValidationDomainError
from mcpmemory.retrieval.embeddings import (
    EmbeddingModelSpec,
    cosine_similarity,
    validate_vector_for_spec,
)
from mcpmemory.retrieval.hybrid import reciprocal_rank_fusion
from mcpmemory.retrieval.text_search import (
    SearchFilters,
    SearchHit,
    SearchResultSet,
    build_snippet,
)
from mcpmemory.server.repositories.search import search_project_memories


def _parse_str_list(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, list):
        return tuple(str(item) for item in raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed)
    return ()


def upsert_memory_embedding(
    connection: Connection,
    *,
    project_id: UUID,
    generation: int,
    memory_id: UUID,
    item_version: int,
    spec: EmbeddingModelSpec,
    vector: Sequence[float],
) -> bool:
    """Persist an embedding only if project, generation, memory and version are still current.

    Returns False (and purges obsolete rows) when the indexing task is stale.
    """
    normalized_vec = validate_vector_for_spec(vector, spec)

    row = connection.execute(
        text(
            """
            SELECT p.state, p.generation, m.state, m.current_version, mv.purged_at
            FROM projects AS p
            JOIN memories AS m
              ON m.project_id = p.id
             AND m.generation = :generation
             AND m.id = :memory_id
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = :item_version
            WHERE p.id = :project_id
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "memory_id": memory_id,
            "item_version": item_version,
        },
    ).fetchone()

    if (
        row is None
        or str(row[0]) == "deleted"
        or int(row[1]) != generation
        or str(row[2]) != "active"
        or int(row[3]) != item_version
        or row[4] is not None
    ):
        connection.execute(
            text(
                """
                DELETE FROM memory_embeddings
                WHERE project_id = :project_id
                  AND generation = :generation
                  AND memory_id = :memory_id
                  AND model_name = :model_name
                  AND model_revision = :model_revision
                """
            ),
            {
                "project_id": project_id,
                "generation": generation,
                "memory_id": memory_id,
                "model_name": spec.model_name,
                "model_revision": spec.model_revision,
            },
        )
        return False

    # Drop any older version embeddings for the same memory/model before upserting current.
    connection.execute(
        text(
            """
            DELETE FROM memory_embeddings
            WHERE project_id = :project_id
              AND generation = :generation
              AND memory_id = :memory_id
              AND model_name = :model_name
              AND model_revision = :model_revision
              AND item_version <> :item_version
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "memory_id": memory_id,
            "model_name": spec.model_name,
            "model_revision": spec.model_revision,
            "item_version": item_version,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO memory_embeddings (
                project_id, generation, memory_id, item_version,
                model_name, model_revision, dimensions, normalized, embedding, updated_at
            ) VALUES (
                :project_id, :generation, :memory_id, :item_version,
                :model_name, :model_revision, :dimensions, TRUE, :embedding, now()
            )
            ON CONFLICT (
                project_id, generation, memory_id, item_version, model_name, model_revision
            ) DO UPDATE SET
                dimensions = EXCLUDED.dimensions,
                embedding = EXCLUDED.embedding,
                updated_at = now()
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "memory_id": memory_id,
            "item_version": item_version,
            "model_name": spec.model_name,
            "model_revision": spec.model_revision,
            "dimensions": spec.dimensions,
            "embedding": list(normalized_vec),
        },
    )
    return True


def vector_search_project_memories(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    filters: SearchFilters,
    query_vector: Sequence[float],
    spec: EmbeddingModelSpec,
) -> list[SearchHit]:
    """Score active current-version embeddings under RLS for matching model/revision/dims."""
    normalized_query = validate_vector_for_spec(query_vector, spec)

    project_row = connection.execute(
        text(
            """
            SELECT p.generation, p.head_rev
            FROM projects AS p
            JOIN project_memberships AS pm ON pm.project_id = p.id
            WHERE p.id = :project_id
              AND pm.user_id = :user_id
              AND p.state <> 'deleted'
            """
        ),
        {"project_id": project_id, "user_id": user_id},
    ).fetchone()
    if project_row is None:
        raise NotFoundError("project_not_found", "Project not found.")

    generation = int(project_row[0])
    head_rev = int(project_row[1])
    rows = connection.execute(
        text(
            """
            SELECT
                m.id,
                m.current_version,
                m.updated_rev,
                m.memory_type,
                e.actor_username,
                mv.title,
                mv.body,
                mv.components,
                mv.task,
                mv.branch,
                mv.commit_sha,
                mv.created_at,
                me.embedding
            FROM memory_embeddings AS me
            JOIN memories AS m
              ON m.project_id = me.project_id
             AND m.generation = me.generation
             AND m.id = me.memory_id
             AND m.current_version = me.item_version
            JOIN memory_versions AS mv
              ON mv.project_id = m.project_id
             AND mv.generation = m.generation
             AND mv.memory_id = m.id
             AND mv.version = m.current_version
            JOIN events AS e
              ON e.project_id = m.project_id
             AND e.generation = m.generation
             AND e.rev = m.updated_rev
            WHERE me.project_id = :project_id
              AND me.generation = :generation
              AND me.model_name = :model_name
              AND me.model_revision = :model_revision
              AND me.dimensions = :dimensions
              AND m.state = 'active'
              AND mv.purged_at IS NULL
              AND (
                  CAST(:comp_filter AS text) IS NULL
                  OR EXISTS (
                      SELECT 1 FROM jsonb_array_elements_text(mv.components) AS c
                      WHERE lower(c) = CAST(:comp_filter AS text)
                  )
              )
              AND (
                  CAST(:task_filter AS text) IS NULL
                  OR lower(COALESCE(mv.task, '')) = CAST(:task_filter AS text)
              )
              AND (
                  CAST(:author_filter AS text) IS NULL
                  OR lower(e.actor_username) = CAST(:author_filter AS text)
              )
              AND (
                  CAST(:type_filter AS text) IS NULL
                  OR lower(m.memory_type) = CAST(:type_filter AS text)
              )
              AND (
                  CAST(:since_ts AS timestamptz) IS NULL
                  OR mv.created_at >= CAST(:since_ts AS timestamptz)
              )
              AND (
                  CAST(:until_ts AS timestamptz) IS NULL
                  OR mv.created_at <= CAST(:until_ts AS timestamptz)
              )
            """
        ),
        {
            "project_id": project_id,
            "generation": generation,
            "model_name": spec.model_name,
            "model_revision": spec.model_revision,
            "dimensions": spec.dimensions,
            "comp_filter": (
                filters.component.strip().lower()
                if filters.component and filters.component.strip()
                else None
            ),
            "task_filter": (
                filters.task.strip().lower() if filters.task and filters.task.strip() else None
            ),
            "author_filter": (
                filters.author.strip().lower()
                if filters.author and filters.author.strip()
                else None
            ),
            "type_filter": (
                filters.memory_type.strip().lower()
                if filters.memory_type and filters.memory_type.strip()
                else None
            ),
            "since_ts": filters.since.strip() if filters.since and filters.since.strip() else None,
            "until_ts": filters.until.strip() if filters.until and filters.until.strip() else None,
        },
    ).fetchall()

    candidates: list[SearchHit] = []
    for row in rows:
        stored_vec = row[12]
        if not isinstance(stored_vec, (list, tuple)) or len(stored_vec) != spec.dimensions:
            continue
        sim = cosine_similarity(normalized_query, stored_vec)
        if sim <= 0.0:
            continue
        candidates.append(
            SearchHit(
                visibility="shared",
                source="server_postgres",
                memory_id=UUID(str(row[0])),
                current_version=int(row[1]),
                event_rev=int(row[2]),
                applied_rev=head_rev,
                memory_type=str(row[3]),
                author_username=str(row[4]),
                title=str(row[5]),
                snippet=build_snippet(str(row[6]), filters.query),
                components=_parse_str_list(row[7]),
                task=str(row[8]) if row[8] is not None else None,
                branch=str(row[9]) if row[9] is not None else None,
                commit=str(row[10]) if row[10] is not None else None,
                updated_at=row[11].isoformat() if hasattr(row[11], "isoformat") else str(row[11]),
                match_reason="semantic_match",
                tier=1,
                rank_score=sim,
            )
        )
    candidates.sort(key=lambda h: (-h.rank_score, -h.event_rev, str(h.memory_id)))
    return candidates[: min(filters.limit * 2, 100)]


def hybrid_search_project_memories(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    filters: SearchFilters,
    query_vector: Sequence[float] | None = None,
    spec: EmbeddingModelSpec | None = None,
) -> tuple[SearchResultSet, bool, str | None]:
    """Run textual search and fuse optional vector hits via RRF with immediate fallback."""
    textual_result = search_project_memories(
        connection,
        user_id=user_id,
        project_id=project_id,
        filters=filters,
    )
    if query_vector is None or spec is None:
        return textual_result, False, "vector_disabled"

    try:
        vector_hits = vector_search_project_memories(
            connection,
            user_id=user_id,
            project_id=project_id,
            filters=filters,
            query_vector=query_vector,
            spec=spec,
        )
    except ValidationDomainError:
        return textual_result, False, "vector_invalid"

    if not vector_hits:
        return textual_result, False, "vector_index_empty"

    fused = reciprocal_rank_fusion(
        textual_result.hits,
        vector_hits,
        limit=filters.limit,
    )
    return (
        SearchResultSet(
            query=textual_result.query,
            source=textual_result.source,
            project_id=textual_result.project_id,
            generation=textual_result.generation,
            applied_rev=textual_result.applied_rev,
            server_head=textual_result.server_head,
            hits=tuple(fused),
        ),
        True,
        None,
    )
