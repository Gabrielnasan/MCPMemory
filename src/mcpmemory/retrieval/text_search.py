"""Pure-Python text search models, identifier helpers and deterministic ranking utilities."""

import re
from dataclasses import dataclass
from uuid import UUID

MAX_SNIPPET_LENGTH = 240
IDENTIFIER_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/-]*$")
_FTS_SAFE_TOKEN_RE = re.compile(r"[A-Za-z0-9_.:/-]+")


@dataclass(frozen=True)
class SearchFilters:
    """Validated query parameters shared between PostgreSQL and SQLite FTS5 search."""

    query: str
    component: str | None = None
    task: str | None = None
    author: str | None = None
    memory_type: str | None = None
    since: str | None = None
    until: str | None = None
    limit: int = 20
    include_private: bool = False


@dataclass(frozen=True)
class SearchHit:
    """Normalized search result distinguishing visibility, origin, version and applied rev."""

    visibility: str  # shared | private
    source: str  # server_postgres | local_mirror | local_private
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
    match_reason: str  # exact_id | exact_symbol | text_match
    tier: int
    rank_score: float
    updated_at: str = ""


@dataclass(frozen=True)
class SearchResultSet:
    """Search response wrapper carrying revision provenance without mutating cursors."""

    query: str
    source: str  # server_postgres | local_mirror
    project_id: UUID
    generation: int
    applied_rev: int
    server_head: int | None
    hits: tuple[SearchHit, ...]


def is_identifier_query(query: str) -> bool:
    """Return True when the query looks like a code symbol, identifier or dotted path."""
    return bool(IDENTIFIER_TOKEN_RE.fullmatch(query.strip()))


def build_snippet(body: str, query: str, *, max_length: int = MAX_SNIPPET_LENGTH) -> str:
    """Extract a compact snippet centered around the first match occurrence."""
    compact = " ".join(body.split())
    if len(compact) <= max_length:
        return compact
    pos = compact.lower().find(query.strip().lower())
    if pos < 0:
        return compact[: max_length - 1] + "…"
    start = max(0, pos - 60)
    end = min(len(compact), start + max_length)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(compact) else ""
    return f"{prefix}{compact[start:end]}{suffix}"


def build_fts5_match_query(raw_query: str) -> str | None:
    """Convert raw user query into a safe quoted SQLite FTS5 MATCH expression."""
    tokens = _FTS_SAFE_TOKEN_RE.findall(raw_query.strip())
    if not tokens:
        return None
    escaped = [f'"{tok.replace(chr(34), "")}"' for tok in tokens if tok]
    if not escaped:
        return None
    return " AND ".join(escaped)


def score_match_tier(
    *,
    query: str,
    memory_id: UUID,
    title: str,
    body: str,
    components: tuple[str, ...],
    task: str | None,
) -> tuple[int, str, float]:
    """Compute (tier, match_reason, tie_score) prioritizing exact IDs and symbols."""
    q_stripped = query.strip()
    q_lower = q_stripped.lower()
    if str(memory_id).lower() == q_lower:
        return 4, "exact_id", 1000.0
    if task is not None and task.strip().lower() == q_lower:
        return 3, "exact_id", 900.0

    if is_identifier_query(q_stripped):
        symbol_re = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(q_stripped)}(?![A-Za-z0-9_])")
        if (
            symbol_re.search(title)
            or symbol_re.search(body)
            or any(symbol_re.fullmatch(comp) for comp in components)
        ):
            return 2, "exact_symbol", 500.0

    score = 0.0
    if q_lower in title.lower():
        score += 100.0
    if any(q_lower in comp.lower() for comp in components):
        score += 60.0
    if task is not None and q_lower in task.lower():
        score += 40.0
    if q_lower in body.lower():
        score += 20.0
    if score > 0:
        return 1, "text_match", score
    return 0, "none", 0.0


def sort_search_hits(hits: list[SearchHit]) -> list[SearchHit]:
    """Sort hits stably by tier, relevance score, newest revision and memory ID."""
    return sorted(
        hits,
        key=lambda item: (-item.tier, -item.rank_score, -item.event_rev, str(item.memory_id)),
    )
