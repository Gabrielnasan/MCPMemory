"""Deterministic text and exact-identifier search over SQLite FTS5 and remote PostgreSQL."""

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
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

if TYPE_CHECKING:
    from mcpmemory.retrieval.hybrid import HybridSearchReport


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


def _content_hash(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def index_local_embeddings(
    store: LocalMemoryStore,
    embedder: object,
    *,
    directory: Path | None = None,
    include_private: bool = True,
) -> dict[str, int]:
    """Compute and persist local normalized embeddings on demand; private vectors stay local."""
    from mcpmemory.retrieval.embeddings import IdleManagedEmbedder

    if not isinstance(embedder, IdleManagedEmbedder):
        raise ValidationDomainError(
            "invalid_embedder",
            "Embedder local inválido.",
        )
    binding = store.resolve_binding(directory)
    spec = embedder.spec
    shared_indexed = 0
    private_indexed = 0

    for memory in store.list_shared_memories(binding):
        if memory.state is not MemoryState.ACTIVE or memory.title is None or memory.body is None:
            store.delete_embeddings_for_item(binding, scope_kind="shared", item_id=memory.memory_id)
            continue
        text_blob = (
            f"{memory.title} {' '.join(memory.components)} {memory.task or ''} {memory.body}"
        ).strip()
        vec = embedder.embed_texts([text_blob])[0]
        store.upsert_embedding(
            binding,
            scope_kind="shared",
            item_id=memory.memory_id,
            item_version=memory.current_version,
            content_hash=_content_hash(text_blob),
            model_name=spec.model_name,
            model_revision=spec.model_revision,
            dimensions=spec.dimensions,
            vector=vec,
        )
        shared_indexed += 1

    if include_private:
        for note in store.list_private_notes(binding):
            payload = note.payload
            text_blob = (
                f"{payload.title} {' '.join(payload.components)} "
                f"{payload.task or ''} {payload.body}"
            ).strip()
            vec = embedder.embed_texts([text_blob])[0]
            store.upsert_embedding(
                binding,
                scope_kind="private",
                item_id=note.note_id,
                item_version=1,
                content_hash=_content_hash(text_blob),
                model_name=spec.model_name,
                model_revision=spec.model_revision,
                dimensions=spec.dimensions,
                vector=vec,
            )
            private_indexed += 1

    return {"shared_indexed": shared_indexed, "private_indexed": private_indexed}


def _vector_hits_local(
    store: LocalMemoryStore,
    filters: SearchFilters,
    *,
    directory: Path | None,
    query_vector: tuple[float, ...],
    model_name: str,
    model_revision: str,
    dimensions: int,
    applied_rev: int,
) -> list[SearchHit]:
    from mcpmemory.retrieval.embeddings import cosine_similarity

    binding = store.resolve_binding(directory)
    comp_filter = filters.component.strip().lower() if filters.component else None
    task_filter = filters.task.strip().lower() if filters.task else None
    author_filter = filters.author.strip().lower() if filters.author else None
    type_filter = filters.memory_type.strip().lower() if filters.memory_type else None
    hits: list[SearchHit] = []

    shared_vecs = store.list_embeddings(
        binding,
        scope_kind="shared",
        model_name=model_name,
        model_revision=model_revision,
        dimensions=dimensions,
    )
    for memory in store.list_shared_memories(binding):
        if memory.state is not MemoryState.ACTIVE or memory.title is None or memory.body is None:
            continue
        entry = shared_vecs.get(memory.memory_id)
        if entry is None or entry[0] != memory.current_version:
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
        sim = cosine_similarity(query_vector, entry[2])
        if sim <= 0.0:
            continue
        hits.append(
            SearchHit(
                visibility="shared",
                source="local_mirror",
                memory_id=memory.memory_id,
                title=memory.title,
                snippet=build_snippet(memory.body, filters.query),
                memory_type=memory.memory_type,
                author_username=memory.author_username,
                components=memory.components,
                task=memory.task,
                branch=memory.branch,
                commit=memory.commit,
                current_version=memory.current_version,
                event_rev=memory.event_rev,
                applied_rev=applied_rev,
                match_reason="semantic_match",
                tier=1,
                rank_score=sim,
                updated_at=memory.updated_at,
            )
        )

    if filters.include_private:
        private_vecs = store.list_embeddings(
            binding,
            scope_kind="private",
            model_name=model_name,
            model_revision=model_revision,
            dimensions=dimensions,
        )
        for note in store.list_private_notes(binding):
            entry = private_vecs.get(note.note_id)
            if entry is None:
                continue
            payload = note.payload
            text_blob = (
                f"{payload.title} {' '.join(payload.components)} "
                f"{payload.task or ''} {payload.body}"
            ).strip()
            if entry[1] != _content_hash(text_blob):
                continue
            if comp_filter and not any(c.lower() == comp_filter for c in payload.components):
                continue
            if task_filter and (payload.task is None or payload.task.lower() != task_filter):
                continue
            if author_filter and binding.account_username.lower() != author_filter:
                continue
            if type_filter and payload.memory_type.value.lower() != type_filter:
                continue
            if not _matches_timestamp_bounds(
                note.updated_at, since=filters.since, until=filters.until
            ):
                continue
            sim = cosine_similarity(query_vector, entry[2])
            if sim <= 0.0:
                continue
            hits.append(
                SearchHit(
                    visibility="private",
                    source="local_private",
                    memory_id=note.note_id,
                    title=payload.title,
                    snippet=build_snippet(payload.body, filters.query),
                    memory_type=payload.memory_type.value,
                    author_username=binding.account_username,
                    components=payload.components,
                    task=payload.task,
                    branch=payload.branch,
                    commit=payload.commit,
                    current_version=None,
                    event_rev=note.base_rev,
                    applied_rev=applied_rev,
                    match_reason="semantic_match",
                    tier=1,
                    rank_score=sim,
                    updated_at=note.updated_at,
                )
            )
    return hits


def hybrid_search_memories_unified(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None,
    *,
    filters: SearchFilters,
    embedder: object | None = None,
    directory: Path | None = None,
) -> "HybridSearchReport":
    """Combine textual search with optional local embeddings via RRF; private vectors stay local."""
    from mcpmemory.retrieval.embeddings import IdleManagedEmbedder
    from mcpmemory.retrieval.hybrid import HybridSearchReport, reciprocal_rank_fusion

    textual = search_memories_unified(store, api_client, filters=filters, directory=directory)
    if embedder is None or not isinstance(embedder, IdleManagedEmbedder):
        return HybridSearchReport(
            result=textual,
            hybrid_used=False,
            fallback_reason="embedder_unavailable",
            text_candidates=len(textual.hits),
            vector_candidates=0,
            model_name=None,
            model_revision=None,
        )

    spec = embedder.spec
    try:
        query_vector = embedder.embed_texts([filters.query.strip()])[0]
    except DomainError:
        return HybridSearchReport(
            result=textual,
            hybrid_used=False,
            fallback_reason="embedder_unavailable",
            text_candidates=len(textual.hits),
            vector_candidates=0,
            model_name=spec.model_name,
            model_revision=spec.model_revision,
        )

    binding = store.resolve_binding(directory)
    vector_hits: list[SearchHit] = []
    if binding.mode is BindingMode.REMOTE and api_client is not None:
        try:
            remote = api_client.hybrid_search_memories(
                binding.project_id,
                query=filters.query.strip(),
                component=filters.component,
                task=filters.task,
                author=filters.author,
                memory_type=filters.memory_type,
                since=filters.since,
                until=filters.until,
                limit=filters.limit,
                query_vector=list(query_vector),
                model_name=spec.model_name,
                model_revision=spec.model_revision,
                dimensions=spec.dimensions,
            )
            if remote.get("hybrid_used"):
                for raw in remote.get("hits", []):
                    vector_hits.append(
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
                            applied_rev=textual.applied_rev,
                            match_reason=str(raw["match_reason"]),
                            tier=int(raw["tier"]),
                            rank_score=float(raw["rank_score"]),
                            updated_at=str(raw.get("updated_at", "")),
                        )
                    )
        except DomainError as exc:
            if exc.code != "network_error":
                raise

    local_vec_hits = _vector_hits_local(
        store,
        filters,
        directory=directory,
        query_vector=query_vector,
        model_name=spec.model_name,
        model_revision=spec.model_revision,
        dimensions=spec.dimensions,
        applied_rev=textual.applied_rev,
    )
    if not vector_hits:
        vector_hits = local_vec_hits
    elif filters.include_private:
        vector_hits.extend(h for h in local_vec_hits if h.visibility == "private")

    if not vector_hits:
        return HybridSearchReport(
            result=textual,
            hybrid_used=False,
            fallback_reason="vector_index_empty",
            text_candidates=len(textual.hits),
            vector_candidates=0,
            model_name=spec.model_name,
            model_revision=spec.model_revision,
        )

    fused = reciprocal_rank_fusion(textual.hits, vector_hits, limit=filters.limit)
    return HybridSearchReport(
        result=SearchResultSet(
            query=textual.query,
            source=textual.source,
            project_id=textual.project_id,
            generation=textual.generation,
            applied_rev=textual.applied_rev,
            server_head=textual.server_head,
            hits=tuple(fused),
        ),
        hybrid_used=True,
        fallback_reason=None,
        text_candidates=len(textual.hits),
        vector_candidates=len(vector_hits),
        model_name=spec.model_name,
        model_revision=spec.model_revision,
    )
