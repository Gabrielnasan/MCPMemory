"""PostgreSQL full-text and exact-identifier search repository (zero AI/vectors)."""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import Connection, text

from mcpmemory.domain.errors import NotFoundError, ValidationDomainError
from mcpmemory.retrieval.text_search import (
    SearchFilters,
    SearchHit,
    SearchResultSet,
    build_snippet,
    is_identifier_query,
    sort_search_hits,
)

_SEARCH_SQL = text(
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
        CASE
            WHEN lower(CAST(m.id AS text)) = :query_lower THEN 4
            WHEN lower(COALESCE(mv.task, '')) = :query_lower THEN 3
            WHEN :is_ident AND (
                position(:query_lower in lower(COALESCE(mv.title, ''))) > 0
                OR position(:query_lower in lower(COALESCE(mv.body, ''))) > 0
                OR EXISTS (
                    SELECT 1 FROM jsonb_array_elements_text(mv.components) AS c
                    WHERE lower(c) = :query_lower
                )
            ) THEN 2
            ELSE 1
        END AS tier,
        COALESCE(ts_rank_cd(mv.search_tsv, plainto_tsquery('simple', :query)), 0.0)
            AS ts_rank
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
      AND (
          lower(CAST(m.id AS text)) = :query_lower
          OR lower(COALESCE(mv.task, '')) = :query_lower
          OR mv.title ILIKE :like_pattern ESCAPE '\\'
          OR mv.body ILIKE :like_pattern ESCAPE '\\'
          OR EXISTS (
              SELECT 1 FROM jsonb_array_elements_text(mv.components) AS c
              WHERE c ILIKE :like_pattern ESCAPE '\\'
          )
          OR mv.search_tsv @@ plainto_tsquery('simple', :query)
      )
    ORDER BY tier DESC, ts_rank DESC, m.updated_rev DESC, m.id ASC
    LIMIT :limit
    """
)


def _parse_str_list(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, list):
        return tuple(str(item) for item in raw)
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return tuple(str(item) for item in parsed)
    return ()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_project_memories(
    connection: Connection,
    *,
    user_id: UUID,
    project_id: UUID,
    filters: SearchFilters,
) -> SearchResultSet:
    """Search active current-version memories in PostgreSQL under transaction-scoped RLS."""
    q = filters.query.strip()
    if not q:
        raise ValidationDomainError("invalid_query", "Search query must not be empty.")
    if filters.limit < 1 or filters.limit > 100:
        raise ValidationDomainError("invalid_limit", "Search limit must be between 1 and 100.")

    project_row = connection.execute(
        text(
            """
            SELECT p.id, p.generation, p.head_rev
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

    generation = int(project_row[1])
    head_rev = int(project_row[2])
    params: dict[str, Any] = {
        "project_id": project_id,
        "generation": generation,
        "query": q,
        "query_lower": q.lower(),
        "like_pattern": f"%{_escape_like(q)}%",
        "is_ident": is_identifier_query(q),
        "comp_filter": (
            filters.component.strip().lower()
            if filters.component and filters.component.strip()
            else None
        ),
        "task_filter": (
            filters.task.strip().lower() if filters.task and filters.task.strip() else None
        ),
        "author_filter": (
            filters.author.strip().lower() if filters.author and filters.author.strip() else None
        ),
        "type_filter": (
            filters.memory_type.strip().lower()
            if filters.memory_type and filters.memory_type.strip()
            else None
        ),
        "since_ts": filters.since.strip() if filters.since and filters.since.strip() else None,
        "until_ts": filters.until.strip() if filters.until and filters.until.strip() else None,
        "limit": filters.limit,
    }

    rows = connection.execute(_SEARCH_SQL, params).fetchall()
    hits: list[SearchHit] = []
    for row in rows:
        tier = int(row[12])
        if tier >= 3:
            reason = "exact_id"
        elif tier == 2:
            reason = "exact_symbol"
        else:
            reason = "text_match"
        hits.append(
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
                snippet=build_snippet(str(row[6]), q),
                components=_parse_str_list(row[7]),
                task=str(row[8]) if row[8] is not None else None,
                branch=str(row[9]) if row[9] is not None else None,
                commit=str(row[10]) if row[10] is not None else None,
                updated_at=row[11].isoformat() if hasattr(row[11], "isoformat") else str(row[11]),
                match_reason=reason,
                tier=tier,
                rank_score=float(row[13]),
            )
        )

    ordered = sort_search_hits(hits)
    return SearchResultSet(
        query=q,
        source="server_postgres",
        project_id=project_id,
        generation=generation,
        applied_rev=head_rev,
        server_head=head_rev,
        hits=tuple(ordered[: filters.limit]),
    )
