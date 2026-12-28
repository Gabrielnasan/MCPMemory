"""Shared deterministic 2-hop inverse impact traversal with cycle guard and deduplication."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from mcpmemory.graph.models import (
    IMPACT_RELATION_TYPES,
    MAX_IMPACT_HOPS,
    MAX_NEIGHBORS_PER_NODE,
    ImpactedNode,
    ImpactPath,
    ImpactResult,
    ImpactStep,
    RelationRecord,
    RelationState,
    RelationType,
)

IncomingEdgesLoader = Callable[[UUID, int], list[RelationRecord]]


@dataclass
class _NodeAccumulator:
    title: str
    memory_type: str
    current_version: int
    min_hops: int
    paths: list[ImpactPath] = field(default_factory=list)
    signatures: set[tuple[UUID, ...]] = field(default_factory=set)


def traverse_impact(
    *,
    project_id: UUID,
    generation: int,
    root_memory_id: UUID,
    applied_rev: int,
    load_incoming_edges: IncomingEdgesLoader,
    max_hops: int = MAX_IMPACT_HOPS,
    max_neighbors_per_node: int = MAX_NEIGHBORS_PER_NODE,
) -> ImpactResult:
    """Follow inverse DEPENDE_DE and TESTA edges up to 2 hops without duplicating nodes."""
    bounded_hops = max(1, min(max_hops, MAX_IMPACT_HOPS))
    bounded_neighbors = max(1, min(max_neighbors_per_node, MAX_NEIGHBORS_PER_NODE))
    truncated = False
    grouped: dict[UUID, _NodeAccumulator] = {}

    def _visit(
        current_id: UUID,
        hop: int,
        visited_in_path: frozenset[UUID],
        accumulated_steps: tuple[ImpactStep, ...],
    ) -> None:
        nonlocal truncated
        if hop > bounded_hops:
            return
        # Request one extra row to detect truncation deterministically.
        edges = load_incoming_edges(current_id, bounded_neighbors + 1)
        if len(edges) > bounded_neighbors:
            truncated = True
            edges = edges[:bounded_neighbors]

        edges_sorted = sorted(
            edges,
            key=lambda rel: (rel.relation_type.value, str(rel.source_id), str(rel.relation_id)),
        )
        for rel in edges_sorted:
            if rel.state is not RelationState.ACTIVE:
                continue
            if rel.relation_type not in IMPACT_RELATION_TYPES:
                continue
            if rel.evidence is None or rel.target_id != current_id:
                continue
            neighbor_id = rel.source_id
            if neighbor_id in visited_in_path:
                # Cycle guard: skip revisiting any node already on the current path.
                continue

            step = ImpactStep(
                relation_id=rel.relation_id,
                relation_type=rel.relation_type,
                from_id=current_id,
                to_id=neighbor_id,
                to_title=rel.source_title or str(neighbor_id),
                to_type=rel.source_type or "unknown",
                to_version=rel.source_version,
                evidence=rel.evidence,
                event_rev=rel.event_rev,
            )
            new_steps = (*accumulated_steps, step)
            rel_sig = tuple(s.relation_id for s in new_steps)

            acc = grouped.get(neighbor_id)
            if acc is None:
                acc = _NodeAccumulator(
                    title=step.to_title,
                    memory_type=step.to_type,
                    current_version=step.to_version,
                    min_hops=hop,
                )
                grouped[neighbor_id] = acc
            if rel_sig not in acc.signatures:
                acc.signatures.add(rel_sig)
                acc.paths.append(ImpactPath(steps=new_steps))
                if hop < acc.min_hops:
                    acc.min_hops = hop

            # Stop expanding past TESTA edges or nodes of type `test` (spec section 5.2).
            if rel.relation_type is RelationType.TESTA or step.to_type == "test":
                continue
            if hop < bounded_hops:
                _visit(
                    neighbor_id,
                    hop + 1,
                    visited_in_path | {neighbor_id},
                    new_steps,
                )

    _visit(root_memory_id, 1, frozenset({root_memory_id}), ())

    nodes = [
        ImpactedNode(
            memory_id=node_id,
            title=acc.title,
            memory_type=acc.memory_type,
            current_version=acc.current_version,
            min_hops=acc.min_hops,
            paths=tuple(acc.paths),
        )
        for node_id, acc in grouped.items()
    ]
    nodes.sort(key=lambda item: (item.min_hops, item.title.lower(), str(item.memory_id)))

    if not nodes:
        message = "nenhuma dependência registrada"
    elif truncated:
        message = (
            f"{len(nodes)} item(ns) impactado(s) encontrado(s) em até {bounded_hops} saltos "
            "(resultado truncado no limite de vizinhos por nó)."
        )
    else:
        message = f"{len(nodes)} item(ns) impactado(s) encontrado(s) em até {bounded_hops} saltos."

    return ImpactResult(
        project_id=project_id,
        generation=generation,
        root_memory_id=root_memory_id,
        max_hops=bounded_hops,
        applied_rev=applied_rev,
        truncated=truncated,
        impacted=tuple(nodes),
        message=message,
    )
