"""Pure-Python domain models for explicit versioned memory relations and impact analysis."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from mcpmemory.domain.errors import ValidationDomainError

MAX_IMPACT_HOPS = 2
MAX_NEIGHBORS_PER_NODE = 30
MAX_EVIDENCE_LENGTH = 2000


class RelationType(StrEnum):
    """Directional relation types allowed in the explicit knowledge graph."""

    DEPENDE_DE = "DEPENDE_DE"
    TESTA = "TESTA"
    IMPLEMENTA = "IMPLEMENTA"
    SUBSTITUI = "SUBSTITUI"
    CONTRADIZ = "CONTRADIZ"


IMPACT_RELATION_TYPES: frozenset[RelationType] = frozenset(
    {RelationType.DEPENDE_DE, RelationType.TESTA}
)


class RelationState(StrEnum):
    """Lifecycle state of a confirmed relation projection."""

    ACTIVE = "active"
    NEEDS_REVALIDATION = "needs_revalidation"
    DELETED = "deleted"


@dataclass(frozen=True)
class RelationPayload:
    """Validated directional relation binding two active memory versions with evidence."""

    source_id: UUID
    source_version: int
    relation_type: RelationType
    target_id: UUID
    target_version: int
    evidence: str

    def normalized(self) -> "RelationPayload":
        """Validate endpoints, versions and evidence bounds."""
        if self.source_id == self.target_id:
            raise ValidationDomainError(
                "invalid_relation_self_reference",
                "Uma relação não pode apontar uma memória para ela mesma.",
            )
        if self.source_version < 1 or self.target_version < 1:
            raise ValidationDomainError(
                "invalid_relation_version",
                "source_version e target_version devem ser >= 1.",
            )
        evidence = self.evidence.strip()
        if not evidence or len(evidence) > MAX_EVIDENCE_LENGTH:
            raise ValidationDomainError(
                "invalid_relation_evidence",
                f"evidence deve ter entre 1 e {MAX_EVIDENCE_LENGTH} caracteres.",
            )
        return RelationPayload(
            source_id=self.source_id,
            source_version=self.source_version,
            relation_type=self.relation_type,
            target_id=self.target_id,
            target_version=self.target_version,
            evidence=evidence,
        )

    def to_canonical_dict(self) -> dict[str, object]:
        """Serialize relation deterministically for canonical hashing and JSON transport."""
        norm = self.normalized()
        return {
            "source_id": str(norm.source_id),
            "source_version": norm.source_version,
            "relation_type": norm.relation_type.value,
            "target_id": str(norm.target_id),
            "target_version": norm.target_version,
            "evidence": norm.evidence,
        }

    @staticmethod
    def from_dict(raw: dict[str, object]) -> "RelationPayload":
        """Parse a RelationPayload from a validated mapping."""
        return RelationPayload(
            source_id=UUID(str(raw["source_id"])),
            source_version=int(str(raw["source_version"])),
            relation_type=RelationType(str(raw["relation_type"])),
            target_id=UUID(str(raw["target_id"])),
            target_version=int(str(raw["target_version"])),
            evidence=str(raw["evidence"]),
        ).normalized()


@dataclass(frozen=True)
class RelationRecord:
    """Projected relation record stored in PostgreSQL and mirrored into SQLite."""

    relation_id: UUID
    current_version: int
    source_id: UUID
    source_version: int
    relation_type: RelationType
    target_id: UUID
    target_version: int
    evidence: str | None
    author_username: str
    event_rev: int
    state: RelationState
    source_title: str | None = None
    target_title: str | None = None
    source_type: str | None = None
    target_type: str | None = None


@dataclass(frozen=True)
class ImpactStep:
    """Single traversed inverse dependency/test edge inside an impact path."""

    relation_id: UUID
    relation_type: RelationType
    from_id: UUID
    to_id: UUID
    to_title: str
    to_type: str
    to_version: int
    evidence: str
    event_rev: int


@dataclass(frozen=True)
class ImpactPath:
    """Complete verified path of 1 or 2 hops from the root memory to an impacted node."""

    steps: tuple[ImpactStep, ...]


@dataclass(frozen=True)
class ImpactedNode:
    """Deduplicated impacted memory grouped with all distinct verified paths leading to it."""

    memory_id: UUID
    title: str
    memory_type: str
    current_version: int
    min_hops: int
    paths: tuple[ImpactPath, ...]


@dataclass(frozen=True)
class ImpactResult:
    """Outcome of a bounded 2-hop inverse impact query."""

    project_id: UUID
    generation: int
    root_memory_id: UUID
    max_hops: int
    applied_rev: int
    truncated: bool
    impacted: tuple[ImpactedNode, ...]
    message: str
