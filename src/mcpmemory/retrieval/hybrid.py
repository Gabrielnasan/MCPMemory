"""Reciprocal Rank Fusion (RRF) combining textual and optional local vector search (F13)."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from uuid import UUID

from mcpmemory.retrieval.text_search import SearchHit, SearchResultSet, sort_search_hits

DEFAULT_RRF_K = 60


@dataclass(frozen=True)
class HybridSearchReport:
    """Search outcome indicating whether vector fusion ran or fell back to textual search."""

    result: SearchResultSet
    hybrid_used: bool
    fallback_reason: str | None
    text_candidates: int
    vector_candidates: int
    model_name: str | None
    model_revision: str | None


def _hit_key(hit: SearchHit) -> tuple[str, UUID]:
    return (hit.visibility, hit.memory_id)


def reciprocal_rank_fusion(
    text_hits: Sequence[SearchHit],
    vector_hits: Sequence[SearchHit],
    *,
    k: int = DEFAULT_RRF_K,
    limit: int = 20,
) -> list[SearchHit]:
    """Fuse textual and vector hits via RRF while keeping exact ID/symbol priority intact."""
    if not vector_hits:
        return sort_search_hits(list(text_hits))[:limit]

    text_ordered = sort_search_hits(list(text_hits))
    vec_ordered = sorted(
        vector_hits,
        key=lambda item: (-item.rank_score, -item.event_rev, str(item.memory_id)),
    )

    text_ranks: dict[tuple[str, UUID], int] = {}
    vec_ranks: dict[tuple[str, UUID], int] = {}
    chosen: dict[tuple[str, UUID], SearchHit] = {}

    for rank, hit in enumerate(text_ordered, start=1):
        key = _hit_key(hit)
        if key not in text_ranks:
            text_ranks[key] = rank
            chosen[key] = hit

    for rank, hit in enumerate(vec_ordered, start=1):
        key = _hit_key(hit)
        if key not in vec_ranks:
            vec_ranks[key] = rank
            if key not in chosen:
                chosen[key] = hit

    fused: list[SearchHit] = []
    for key, base_hit in chosen.items():
        t_rank = text_ranks.get(key)
        v_rank = vec_ranks.get(key)
        rrf_score = (1.0 / (k + t_rank) if t_rank is not None else 0.0) + (
            1.0 / (k + v_rank) if v_rank is not None else 0.0
        )
        tier = base_hit.tier if t_rank is not None else 1
        if tier >= 2:
            reason = base_hit.match_reason
        elif t_rank is not None and v_rank is not None:
            reason = "hybrid_rrf"
        elif v_rank is not None:
            reason = "semantic_match"
        else:
            reason = "text_match"
        fused.append(
            replace(
                base_hit,
                tier=tier,
                match_reason=reason,
                rank_score=round(rrf_score, 8),
            )
        )

    fused.sort(
        key=lambda item: (-item.tier, -item.rank_score, -item.event_rev, str(item.memory_id))
    )
    return fused[:limit]
