"""Deterministic evaluation harness comparing textual vs local hybrid RRF search (F13)."""

import time
import tracemalloc
from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from mcpmemory.retrieval.embeddings import (
    IdleManagedEmbedder,
    cosine_similarity,
    create_local_embedder,
)
from mcpmemory.retrieval.hybrid import reciprocal_rank_fusion
from mcpmemory.retrieval.text_search import (
    SearchHit,
    build_snippet,
    score_match_tier,
    sort_search_hits,
)


@dataclass(frozen=True)
class EvalDocument:
    """Synthetic fixture document for reproducible local retrieval evaluation."""

    memory_id: UUID
    title: str
    body: str
    components: tuple[str, ...]
    task: str | None = None
    memory_type: str = "note"


@dataclass(frozen=True)
class EvalCase:
    """Evaluation query with expected relevant document identifiers."""

    query: str
    relevant_ids: frozenset[UUID]
    category: str


@dataclass(frozen=True)
class MethodMetrics:
    """Measured retrieval quality, latency and memory footprint for one search method."""

    hit_at_5: float
    recall_at_5: float
    precision_at_5: float
    mrr: float
    avg_latency_ms: float
    peak_memory_kib: float


@dataclass(frozen=True)
class EvaluationReport:
    """Side-by-side comparison between pure textual search and optional hybrid RRF search."""

    cases_evaluated: int
    textual: MethodMetrics
    hybrid: MethodMetrics
    model_name: str
    model_revision: str
    dimensions: int
    unloaded_after_idle: bool


def default_leds_eval_dataset() -> tuple[list[EvalDocument], list[EvalCase]]:
    """Return a realistic bilingual dataset covering exact symbols and vocabulary variance."""
    id_edges = UUID("10000000-0000-0000-0000-000000000001")
    id_pillars = UUID("10000000-0000-0000-0000-000000000002")
    id_sync = UUID("10000000-0000-0000-0000-000000000003")
    id_walls = UUID("10000000-0000-0000-0000-000000000004")
    id_auth = UUID("10000000-0000-0000-0000-000000000005")
    id_backup = UUID("10000000-0000-0000-0000-000000000006")

    docs = [
        EvalDocument(
            memory_id=id_edges,
            title="Arestas do mapa",
            body="Implementa validateEdge e valida conectividade entre bordas e vertices.",
            components=("arestas",),
            task="T-10",
            memory_type="component",
        ),
        EvalDocument(
            memory_id=id_pillars,
            title="Pilastras verticais",
            body="Posicionamento das colunas de sustentacao acopladas as arestas.",
            components=("pilastras",),
            task="T-11",
            memory_type="component",
        ),
        EvalDocument(
            memory_id=id_sync,
            title="Sincronizacao concorrente",
            body="Publicacao serializada com FOR UPDATE garantindo cursores contiguos.",
            components=("sync",),
            task="T-12",
            memory_type="decision",
        ),
        EvalDocument(
            memory_id=id_walls,
            title="Paredes perimetrais",
            body="Fechamento lateral apoiado nas pilastras e arestas externas.",
            components=("paredes",),
            task="T-13",
            memory_type="component",
        ),
        EvalDocument(
            memory_id=id_auth,
            title="Autenticacao e RLS",
            body="Tokens pessoais SHA-256 com politicas row level security no PostgreSQL.",
            components=("auth",),
            task="T-14",
            memory_type="decision",
        ),
        EvalDocument(
            memory_id=id_backup,
            title="Restauracao isolada",
            body="Dump custom com checksum SHA-256 e reaplicacao idempotente de exclusoes.",
            components=("backup",),
            task="T-15",
            memory_type="note",
        ),
    ]
    cases = [
        EvalCase("validateEdge", frozenset({id_edges}), "exact_symbol"),
        EvalCase("pilastras", frozenset({id_pillars}), "exact_component"),
        EvalCase("colunas sustentacao", frozenset({id_pillars}), "vocabulary_variance"),
        EvalCase("bordas vertices", frozenset({id_edges}), "vocabulary_variance"),
        EvalCase("sincronizar concorrente", frozenset({id_sync}), "morphology"),
        EvalCase("restaurar dumps", frozenset({id_backup}), "morphology"),
    ]
    return docs, cases


def _score_metrics(
    ranked_lists: Sequence[list[UUID]],
    cases: Sequence[EvalCase],
    *,
    elapsed_ms: float,
    peak_kib: float,
) -> MethodMetrics:
    total = len(cases)
    if total == 0:
        return MethodMetrics(0.0, 0.0, 0.0, 0.0, 0.0, round(peak_kib, 2))
    hits_5 = 0.0
    recall_sum = 0.0
    precision_sum = 0.0
    mrr_sum = 0.0

    for ids, case in zip(ranked_lists, cases, strict=True):
        top5 = ids[:5]
        matched = [doc_id for doc_id in top5 if doc_id in case.relevant_ids]
        if matched:
            hits_5 += 1.0
        recall_sum += len(matched) / len(case.relevant_ids)
        precision_sum += len(matched) / 5.0
        for rank, doc_id in enumerate(ids, start=1):
            if doc_id in case.relevant_ids:
                mrr_sum += 1.0 / rank
                break

    return MethodMetrics(
        hit_at_5=round(hits_5 / total, 4),
        recall_at_5=round(recall_sum / total, 4),
        precision_at_5=round(precision_sum / total, 4),
        mrr=round(mrr_sum / total, 4),
        avg_latency_ms=round(elapsed_ms / total, 4),
        peak_memory_kib=round(peak_kib, 2),
    )


def _doc_text(doc: EvalDocument) -> str:
    return f"{doc.title} {' '.join(doc.components)} {doc.task or ''} {doc.body}"


def _textual_search_docs(docs: Sequence[EvalDocument], query: str) -> list[SearchHit]:
    hits: list[SearchHit] = []
    for idx, doc in enumerate(docs, start=1):
        tier, reason, score = score_match_tier(
            query=query,
            memory_id=doc.memory_id,
            title=doc.title,
            body=doc.body,
            components=doc.components,
            task=doc.task,
        )
        if tier == 0:
            continue
        hits.append(
            SearchHit(
                visibility="shared",
                source="local_mirror",
                memory_id=doc.memory_id,
                title=doc.title,
                snippet=build_snippet(doc.body, query),
                memory_type=doc.memory_type,
                author_username="eval",
                components=doc.components,
                task=doc.task,
                branch=None,
                commit=None,
                current_version=1,
                event_rev=idx,
                applied_rev=len(docs),
                match_reason=reason,
                tier=tier,
                rank_score=score,
            )
        )
    return sort_search_hits(hits)


def evaluate_search_methods(
    documents: Sequence[EvalDocument],
    cases: Sequence[EvalCase],
    *,
    embedder: IdleManagedEmbedder | None = None,
) -> EvaluationReport:
    """Measure top-5 quality, latency, peak RAM and idle unload for textual vs hybrid RRF."""
    now = 0.0

    def fake_clock() -> float:
        return now

    active_embedder = embedder or create_local_embedder(
        idle_timeout_seconds=1.0,
        clock=fake_clock,
        start_timer=False,
    )

    tracemalloc.start()
    t0 = time.perf_counter()
    textual_ranked = [
        [h.memory_id for h in _textual_search_docs(documents, c.query)] for c in cases
    ]
    text_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _, text_peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    tracemalloc.start()
    t1 = time.perf_counter()
    doc_vectors = active_embedder.embed_texts([_doc_text(doc) for doc in documents])
    hybrid_ranked: list[list[UUID]] = []
    for case in cases:
        t_hits = _textual_search_docs(documents, case.query)
        q_vec = active_embedder.embed_texts([case.query])[0]
        v_hits: list[SearchHit] = []
        for idx, (doc, d_vec) in enumerate(zip(documents, doc_vectors, strict=True), start=1):
            sim = cosine_similarity(q_vec, d_vec)
            if sim <= 0.0:
                continue
            v_hits.append(
                SearchHit(
                    visibility="shared",
                    source="local_mirror",
                    memory_id=doc.memory_id,
                    title=doc.title,
                    snippet=build_snippet(doc.body, case.query),
                    memory_type=doc.memory_type,
                    author_username="eval",
                    components=doc.components,
                    task=doc.task,
                    branch=None,
                    commit=None,
                    current_version=1,
                    event_rev=idx,
                    applied_rev=len(documents),
                    match_reason="semantic_match",
                    tier=1,
                    rank_score=sim,
                )
            )
        fused = reciprocal_rank_fusion(t_hits, v_hits, limit=5)
        hybrid_ranked.append([h.memory_id for h in fused])
    hybrid_elapsed_ms = (time.perf_counter() - t1) * 1000.0
    _, hybrid_peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    if embedder is None:
        now = 2.0
        unloaded = active_embedder.maybe_unload_if_idle()
    else:
        unloaded = active_embedder.unload()

    return EvaluationReport(
        cases_evaluated=len(cases),
        textual=_score_metrics(
            textual_ranked,
            cases,
            elapsed_ms=text_elapsed_ms,
            peak_kib=text_peak_bytes / 1024.0,
        ),
        hybrid=_score_metrics(
            hybrid_ranked,
            cases,
            elapsed_ms=hybrid_elapsed_ms,
            peak_kib=hybrid_peak_bytes / 1024.0,
        ),
        model_name=active_embedder.spec.model_name,
        model_revision=active_embedder.spec.model_revision,
        dimensions=active_embedder.spec.dimensions,
        unloaded_after_idle=unloaded,
    )
