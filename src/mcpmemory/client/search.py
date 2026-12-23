"""Deterministic local text and exact-identifier search over SQLite without AI or vectors."""

import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mcpmemory.client.store import LocalMemoryStore
from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.domain.operations import MemoryState

_MAX_SNIPPET_LENGTH = 240
_IDENTIFIER_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/-]*$")


@dataclass(frozen=True)
class LocalSearchHit:
    """Single search hit distinguishing visibility, revision and match priority."""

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


def _make_snippet(body: str, query: str) -> str:
    compact = " ".join(body.split())
    if len(compact) <= _MAX_SNIPPET_LENGTH:
        return compact
    pos = compact.lower().find(query.lower())
    if pos < 0:
        return compact[: _MAX_SNIPPET_LENGTH - 1] + "…"
    start = max(0, pos - 60)
    end = min(len(compact), start + _MAX_SNIPPET_LENGTH)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def _score_entry(
    *,
    query: str,
    memory_id: UUID,
    title: str,
    body: str,
    components: tuple[str, ...],
    task: str | None,
) -> tuple[int, str]:
    q_stripped = query.strip()
    q_lower = q_stripped.lower()
    if str(memory_id).lower() == q_lower:
        return 1000, "exact_id"
    if task is not None and task.strip().lower() == q_lower:
        return 900, "exact_id"

    if _IDENTIFIER_TOKEN_RE.fullmatch(q_stripped):
        symbol_re = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(q_stripped)}(?![A-Za-z0-9_])")
        if (
            symbol_re.search(title)
            or symbol_re.search(body)
            or any(symbol_re.fullmatch(c) for c in components)
        ):
            return 500, "exact_symbol"

    score = 0
    if q_lower in title.lower():
        score += 100
    if any(q_lower in comp.lower() for comp in components):
        score += 60
    if task is not None and q_lower in task.lower():
        score += 40
    if q_lower in body.lower():
        score += 20
    return score, "text_match" if score > 0 else "none"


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
    limit: int = 20,
) -> tuple[int, list[LocalSearchHit]]:
    """Search active shared memories (and optionally private notes) without altering cursors."""
    q = query.strip()
    if not q:
        raise ValidationDomainError("invalid_query", "A consulta de busca não pode estar vazia.")
    if limit < 1 or limit > 100:
        raise ValidationDomainError("invalid_limit", "O limite de busca deve estar entre 1 e 100.")

    binding = store.resolve_binding(directory)
    cursor = store.get_or_init_cursor(binding)
    comp_filter = component.strip().lower() if component and component.strip() else None
    task_filter = task.strip().lower() if task and task.strip() else None
    author_filter = author.strip().lower() if author and author.strip() else None
    type_filter = memory_type.strip().lower() if memory_type and memory_type.strip() else None

    hits: list[LocalSearchHit] = []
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

        score, reason = _score_entry(
            query=q,
            memory_id=memory.memory_id,
            title=memory.title,
            body=memory.body,
            components=memory.components,
            task=memory.task,
        )
        if score <= 0:
            continue
        hits.append(
            LocalSearchHit(
                visibility="shared",
                memory_id=memory.memory_id,
                title=memory.title,
                snippet=_make_snippet(memory.body, q),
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
                score=score,
            )
        )

    if include_private:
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

            score, reason = _score_entry(
                query=q,
                memory_id=note.note_id,
                title=payload.title,
                body=payload.body,
                components=payload.components,
                task=payload.task,
            )
            if score <= 0:
                continue
            hits.append(
                LocalSearchHit(
                    visibility="private",
                    memory_id=note.note_id,
                    title=payload.title,
                    snippet=_make_snippet(payload.body, q),
                    memory_type=payload.memory_type.value,
                    author_username=binding.account_username,
                    components=payload.components,
                    task=payload.task,
                    branch=payload.branch,
                    commit=payload.commit,
                    current_version=None,
                    event_rev=note.base_rev,
                    applied_rev=cursor.applied_rev,
                    match_reason=reason,
                    score=score,
                )
            )

    hits.sort(key=lambda item: (-item.score, -item.event_rev, str(item.memory_id)))
    return cursor.applied_rev, hits[:limit]
