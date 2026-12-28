"""Deterministic text and exact-identifier search over SQLite FTS5 and remote PostgreSQL."""

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.store import BindingMode, LocalMemoryStore
from mcpmemory.domain.errors import DomainError, ValidationDomainError
from mcpmemory.domain.operations import MemoryState
from mcpmemory.retrieval.text_search import (
    SearchFilters,
    SearchHit,
    SearchResultSet,
    build_fts5_match_query,
    build_snippet,
    score_match_tier,
    sort_search_hits,
)


@dataclass(frozen=True)
class LocalSearchHit:
    """Single search hit distinguishing visibility, source, revision and match priority."""

    visibility: str
    memory_id: UUID
    title: str
    snippet: str
    memory_type: str
    author_username: str
    components: tuple[str, ...]
    task: str | None
    branch: str | None
    commit: str | None
    current_version: int | None
    event_rev: int
    applied_rev: int
    match_reason: str
    score: int
    source: str = "local_mirror"


def _matches_timestamp_bounds(
    timestamp: str,
    *,
    since: str | None,
    until: str | None,
) -> bool:
    if since and timestamp < since:
        return False
    return not (until and timestamp > until)


def _search_private_notes(
    store: LocalMemoryStore,
    binding_filters: SearchFilters,
    *,
    directory: Path | None,
    applied_rev: int,
) -> list[SearchHit]:
    binding = store.resolve_binding(directory)
    q = binding_filters.query.strip()
    fts_expr = build_fts5_match_query(q)
    fts_scores = store.search_private_note_ids_fts(binding, fts_expr) if fts_expr else {}

    comp_filter = binding_filters.component.strip().lower() if binding_filters.component else None
    task_filter = binding_filters.task.strip().lower() if binding_filters.task else None
    author_filter = binding_filters.author.strip().lower() if binding_filters.author else None
    type_filter = (
        binding_filters.memory_type.strip().lower() if binding_filters.memory_type else None
    )

    hits: list[SearchHit] = []
    for note in store.list_private_notes(binding):
        payload = note.payload
        if comp_filter and not any(c.lower() == comp_filter for c in payload.components):
            continue
        if task_filter and (payload.task is None or payload.task.lower() != task_filter):
            continue
        if author_filter and binding.account_username.lower() != author_filter:
            continue
        if type_filter and payload.memory_type.value.lower() != type_filter:
            continue
        if not _matches_timestamp_bounds(
            note.updated_at, since=binding_filters.since, until=binding_filters.until
        ):
            continue

        tier, reason, fallback_score = score_match_tier(
            query=q,
            memory_id=note.note_id,
            title=payload.title,
            body=payload.body,
            components=payload.components,
            task=payload.task,
        )
        fts_score = fts_scores.get(note.note_id)
        if tier == 0 and fts_score is None:
            continue
        if tier == 0:
            tier = 1
            reason = "text_match"
        rank_score = fallback_score + (fts_score if fts_score is not None else 0.0)
        hits.append(
            SearchHit(
                visibility="private",
                source="local_private",
                memory_id=note.note_id,
                title=payload.title,
                snippet=build_snippet(payload.body, q),
                memory_type=payload.memory_type.value,
                author_username=binding.account_username,
                components=payload.components,
                task=payload.task,
                branch=payload.branch,
                commit=payload.commit,
                current_version=None,
                event_rev=note.base_rev,
                applied_rev=applied_rev,
                match_reason=reason,
                tier=tier,
                rank_score=rank_score,
                updated_at=note.updated_at,
            )
        )
    return hits


def _search_shared_local(
    store: LocalMemoryStore,
    filters: SearchFilters,
    *,
    directory: Path | None,
) -> tuple[int, list[SearchHit]]:
    binding = store.resolve_binding(directory)
    cursor = store.get_or_init_cursor(binding)
    q = filters.query.strip()
    fts_expr = build_fts5_match_query(q)
    fts_scores = store.search_shared_memory_ids_fts(binding, fts_expr) if fts_expr else {}

    comp_filter = filters.component.strip().lower() if filters.component else None
    task_filter = filters.task.strip().lower() if filters.task else None
    author_filter = filters.author.strip().lower() if filters.author else None
    type_filter = filters.memory_type.strip().lower() if filters.memory_type else None

    hits: list[SearchHit] = []
    for memory in store.list_shared_memories(binding):
        if memory.state is not MemoryState.ACTIVE or memory.title is None or memory.body is None:
            continue
        if comp_filter and not any(c.lower() == comp_filter for c in memory.components):
            continue
        if task_filter and (memory.task is None or memory.task.lower() != task_filter):
            continue
        if author_filter and memory.author_username.lower() != author_filter:
            continue
        if type_filter and memory.memory_type.lower() != type_filter:
            continue
        if not _matches_timestamp_bounds(
            memory.updated_at, since=filters.since, until=filters.until
        ):
            continue

        tier, reason, fallback_score = score_match_tier(
            query=q,
            memory_id=memory.memory_id,
            title=memory.title,
            body=memory.body,
            components=memory.components,
            task=memory.task,
        )
        fts_score = fts_scores.get(memory.memory_id)
        if tier == 0 and fts_score is None:
            continue
        if tier == 0:
            tier = 1
            reason = "text_match"
        rank_score = fallback_score + (fts_score if fts_score is not None else 0.0)
        hits.append(
            SearchHit(
                visibility="shared",
                source="local_mirror",
                memory_id=memory.memory_id,
                title=memory.title,
                snippet=build_snippet(memory.body, q),
                memory_type=memory.memory_type,
                author_username=memory.author_username,
                components=memory.components,
                task=memory.task,
                branch=memory.branch,
                commit=memory.commit,
                current_version=memory.current_version,
                event_rev=memory.event_rev,
                applied_rev=cursor.applied_rev,
                match_reason=reason,
                tier=tier,
                rank_score=rank_score,
                updated_at=memory.updated_at,
            )
        )
    return cursor.applied_rev, hits


def search_local_memories(
    store: LocalMemoryStore,
    *,
    query: str,
    directory: Path | None = None,
    include_private: bool = False,
    component: str | None = None,
    task: str | None = None,
    author: str | None = None,
    memory_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
) -> tuple[int, list[LocalSearchHit]]:
    """Search active shared memories (and optional private notes) via FTS5 without cursor edits."""
    q = query.strip()
    if not q:
        raise ValidationDomainError("invalid_query", "A consulta de busca não pode estar vazia.")
    if limit < 1 or limit > 100:
        raise ValidationDomainError("invalid_limit", "O limite de busca deve estar entre 1 e 100.")

    filters = SearchFilters(
        query=q,
        component=component,
        task=task,
        author=author,
        memory_type=memory_type,
        since=since,
        until=until,
        limit=limit,
        include_private=include_private,
    )
    applied_rev, shared_hits = _search_shared_local(store, filters, directory=directory)
    combined = list(shared_hits)
    if include_private:
        combined.extend(
            _search_private_notes(store, filters, directory=directory, applied_rev=applied_rev)
        )
    ordered = sort_search_hits(combined)[:limit]
    return applied_rev, [
        LocalSearchHit(
            visibility=hit.visibility,
            memory_id=hit.memory_id,
            title=hit.title,
            snippet=hit.snippet,
            memory_type=hit.memory_type,
            author_username=hit.author_username,
            components=hit.components,
            task=hit.task,
            branch=hit.branch,
            commit=hit.commit,
            current_version=hit.current_version,
            event_rev=hit.event_rev,
            applied_rev=hit.applied_rev,
            match_reason=hit.match_reason,
            score=int(hit.tier * 1000 + hit.rank_score),
            source=hit.source,
        )
        for hit in ordered
    ]


def search_memories_unified(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None,
    *,
    filters: SearchFilters,
    directory: Path | None = None,
) -> SearchResultSet:
    """Query PostgreSQL for shared memories when online; keep private search strictly local."""
    q = filters.query.strip()
    if not q:
        raise ValidationDomainError("invalid_query", "A consulta de busca não pode estar vazia.")
    if filters.limit < 1 or filters.limit > 100:
        raise ValidationDomainError("invalid_limit", "O limite de busca deve estar entre 1 e 100.")

    binding = store.resolve_binding(directory)
    cursor = store.get_or_init_cursor(binding)
    source = "local_mirror"
    server_head: int | None = None
    shared_hits: list[SearchHit] = []

    if binding.mode is BindingMode.REMOTE and api_client is not None:
        try:
            remote = api_client.search_memories(
                binding.project_id,
                query=q,
                component=filters.component,
                task=filters.task,
                author=filters.author,
                memory_type=filters.memory_type,
                since=filters.since,
                until=filters.until,
                limit=filters.limit,
            )
            source = "server_postgres"
            server_head = (
                int(str(remote["server_head"])) if remote.get("server_head") is not None else None
            )
            for raw in remote.get("hits", []):
                shared_hits.append(
                    SearchHit(
                        visibility="shared",
                        source="server_postgres",
                        memory_id=UUID(str(raw["memory_id"])),
                        title=str(raw["title"]),
                        snippet=str(raw["snippet"]),
                        memory_type=str(raw["type"]),
                        author_username=str(raw["author_username"]),
                        components=tuple(str(c) for c in raw.get("components", ())),
                        task=str(raw["task"]) if raw.get("task") is not None else None,
                        branch=str(raw["branch"]) if raw.get("branch") is not None else None,
                        commit=str(raw["commit"]) if raw.get("commit") is not None else None,
                        current_version=int(raw["version"])
                        if raw.get("version") is not None
                        else None,
                        event_rev=int(raw["rev"]),
                        applied_rev=cursor.applied_rev,
                        match_reason=str(raw["match_reason"]),
                        tier=int(raw["tier"]),
                        rank_score=float(raw["rank_score"]),
                        updated_at=str(raw.get("updated_at", "")),
                    )
                )
        except DomainError as exc:
            if exc.code != "network_error":
                raise
            _, shared_hits = _search_shared_local(store, filters, directory=directory)
    else:
        _, shared_hits = _search_shared_local(store, filters, directory=directory)

    combined = list(shared_hits)
    if filters.include_private:
        combined.extend(
            _search_private_notes(
                store, filters, directory=directory, applied_rev=cursor.applied_rev
            )
        )
    ordered = sort_search_hits(combined)[: filters.limit]
    return SearchResultSet(
        query=q,
        source=source,
        project_id=binding.project_id,
        generation=binding.generation,
        applied_rev=cursor.applied_rev,
        server_head=server_head,
        hits=tuple(ordered),
    )
