"""Pydantic request and response schemas for v1 identity and project endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from mcpmemory.domain.models import ProjectState, Role
from mcpmemory.domain.operations import MemoryType, OperationKind
from mcpmemory.graph.models import RelationType


class WorkspaceResponse(BaseModel):
    """Workspace visible to the authenticated user."""

    id: UUID
    slug: str
    name: str
    role: Role


class MeResponse(BaseModel):
    """Authenticated identity and visible workspaces."""

    user_id: UUID
    username: str
    display_name: str
    workspaces: list[WorkspaceResponse]


class CreateProjectRequest(BaseModel):
    """Request body for creating a new project inside a workspace."""

    slug: str = Field(min_length=2, max_length=63)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    workspace_id: UUID | None = None


class ProjectResponse(BaseModel):
    """Project summary returned to authorized members."""

    id: UUID
    workspace_id: UUID
    workspace_slug: str
    slug: str
    name: str
    state: ProjectState
    generation: int
    head_rev: int
    role: Role
    created_by: UUID
    created_at: datetime
    updated_at: datetime


class ProjectMemberResponse(BaseModel):
    """Membership entry returned for a project."""

    project_id: UUID
    user_id: UUID
    username: str
    display_name: str
    role: Role
    created_at: datetime


class UpsertProjectMemberRequest(BaseModel):
    """Request body for adding or updating a project member role."""

    role: Role


class RelationPayloadSchema(BaseModel):
    """Explicit directional relation binding two active memory versions with evidence."""

    source_id: UUID
    source_version: int = Field(ge=1)
    relation_type: RelationType
    target_id: UUID
    target_version: int = Field(ge=1)
    evidence: str = Field(min_length=1, max_length=2000)


class MemoryPayloadSchema(BaseModel):
    """Validated payload inside an append-only operation submission."""

    type: MemoryType
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=65_536)
    components: list[str] = Field(default_factory=list, max_length=32)
    task: str | None = Field(default=None, max_length=128)
    branch: str | None = Field(default=None, max_length=128)
    commit: str | None = Field(default=None, max_length=128)
    exclusive_key: str | None = Field(default=None, max_length=128)
    source_refs: list[str] = Field(default_factory=list, max_length=32)
    relation: RelationPayloadSchema | None = None


class SubmitOperationRequest(BaseModel):
    """Request body matching spec section 3.1 operation contract."""

    operation_id: UUID
    generation: int = Field(ge=1)
    base_rev: int = Field(ge=0)
    kind: OperationKind
    memory_id: UUID
    expected_version: int | None = None
    payload: MemoryPayloadSchema | None = None


class OperationReceiptResponse(BaseModel):
    """Server acknowledgement returned for committed or replayed operations."""

    operation_id: UUID
    generation: int
    event_rev: int
    item_version: int
    head_at_commit: int
    previous_head: int
    behind_at_submit: bool
    sync_required: bool


class ProjectStatusResponse(BaseModel):
    """Lightweight project revision marker for sync cycles."""

    project_id: UUID
    slug: str
    state: str
    generation: int
    head_rev: int
    role: str


class EventPayloadResponse(BaseModel):
    """Event content payload (or null title/body when purged)."""

    type: str
    title: str | None
    body: str | None
    components: list[str]
    task: str | None
    branch: str | None
    commit: str | None
    exclusive_key: str | None = None
    source_refs: list[str] = Field(default_factory=list)
    relation: RelationPayloadSchema | None = None


class MemoryEventResponse(BaseModel):
    """Single ordered event returned by the incremental events endpoint."""

    rev: int
    generation: int
    operation_id: UUID
    kind: str
    actor_id: UUID
    actor_username: str
    memory_id: UUID
    item_version: int
    base_rev: int
    purged_at: datetime | None
    created_at: datetime
    payload: EventPayloadResponse


class EventPageResponse(BaseModel):
    """Paginated response for the half-open interval (after, until]."""

    project_id: UUID
    generation: int
    after: int
    until: int
    next_after: int
    has_more: bool
    events: list[MemoryEventResponse]


class MemoryDetailResponse(BaseModel):
    """Current versioned projection of a shared memory (or tombstone marker)."""

    project_id: UUID
    generation: int
    memory_id: UUID
    current_version: int
    state: str
    type: str
    exclusive_key: str | None
    created_by: UUID
    author_username: str
    created_rev: int
    updated_rev: int
    title: str | None
    body: str | None
    components: list[str]
    task: str | None
    branch: str | None
    commit: str | None
    source_refs: list[str]
    relation: RelationPayloadSchema | None = None
    purged_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SearchHitResponse(BaseModel):
    """Single full-text or exact-identifier search hit returned by the API."""

    visibility: str
    source: str
    memory_id: UUID
    title: str
    snippet: str
    type: str
    author_username: str
    components: list[str]
    task: str | None
    branch: str | None
    commit: str | None
    version: int | None
    rev: int
    applied_rev: int
    match_reason: str
    tier: int
    rank_score: float
    updated_at: str


class SearchResponse(BaseModel):
    """Deterministic text search response with provenance metadata."""

    query: str
    source: str
    project_id: UUID
    generation: int
    applied_rev: int
    server_head: int | None
    hits: list[SearchHitResponse]


class RelationResponse(BaseModel):
    """Confirmed active relation verified on both endpoints."""

    relation_id: UUID
    current_version: int
    source_id: UUID
    source_version: int
    source_title: str | None
    source_type: str | None
    relation_type: str
    target_id: UUID
    target_version: int
    target_title: str | None
    target_type: str | None
    evidence: str | None
    author_username: str
    event_rev: int
    state: str


class RelationsListResponse(BaseModel):
    """Explicit relations listing scoped to a project generation."""

    project_id: UUID
    generation: int
    memory_id: UUID
    direction: str
    relation_type: str | None
    applied_rev: int
    relations: list[RelationResponse]
    message: str


class ImpactStepResponse(BaseModel):
    """Single traversed inverse dependency/test step."""

    relation_id: UUID
    relation_type: str
    from_id: UUID
    to_id: UUID
    to_title: str
    to_type: str
    to_version: int
    evidence: str
    event_rev: int


class ImpactPathResponse(BaseModel):
    """Verified path from the root memory to an impacted node."""

    steps: list[ImpactStepResponse]


class ImpactedNodeResponse(BaseModel):
    """Deduplicated impacted memory grouped with all distinct paths."""

    memory_id: UUID
    title: str
    type: str
    current_version: int
    min_hops: int
    paths: list[ImpactPathResponse]


class ImpactResponse(BaseModel):
    """Bounded 2-hop inverse impact response."""

    project_id: UUID
    generation: int
    memory_id: UUID
    max_hops: int
    applied_rev: int
    truncated: bool
    impacted: list[ImpactedNodeResponse]
    message: str


class LifecycleConfirmRequest(BaseModel):
    """Explicit double confirmation required for archive, clear and delete operations."""

    confirm_name: str = Field(min_length=1, max_length=120)
    confirm_project_id: UUID


class LifecycleActionResponse(BaseModel):
    """Outcome of a project lifecycle administrative operation."""

    project_id: UUID
    slug: str
    action: str
    state: str
    generation: int
    head_rev: int
    discarded_jobs: int
    purged_versions: int


class JsonlImportRequest(BaseModel):
    """Raw JSONL payload uploaded to import memories and remapped relations."""

    jsonl: str = Field(min_length=1)


class JsonlImportResponse(BaseModel):
    """Report of imported items and any unmapped orphan relations."""

    imported_memories: int
    imported_relations: int
    orphan_relations: list[dict[str, object]]
    id_map: dict[str, str]


class InboxAckRequest(BaseModel):
    """Identifiers of inbox notifications to mark as delivered."""

    notification_ids: list[UUID] = Field(default_factory=list, max_length=200)


class SnapshotMemoryItem(BaseModel):
    """Current-version memory item (or purged tombstone) included in a consistent snapshot."""

    memory_id: UUID
    current_version: int = Field(ge=1)
    event_rev: int = Field(ge=1)
    author_id: UUID
    author_username: str
    memory_type: str
    title: str | None
    body: str | None
    components: list[str]
    task: str | None
    branch: str | None
    commit_sha: str | None
    exclusive_key: str | None
    source_refs: list[str]
    state: str
    updated_at: str


class SnapshotRelationItem(BaseModel):
    """Relation record (or purged tombstone) included in a consistent snapshot."""

    relation_id: UUID
    current_version: int = Field(ge=1)
    source_id: UUID
    source_version: int = Field(ge=1)
    relation_type: str
    target_id: UUID
    target_version: int = Field(ge=1)
    evidence: str | None
    author_username: str
    event_rev: int = Field(ge=1)
    state: str
    purged_at: str | None
    updated_at: str


class ProjectSnapshotResponse(BaseModel):
    """Read-only consistent project snapshot with SHA-256 integrity digest."""

    project_id: UUID
    generation: int = Field(ge=1)
    snapshot_rev: int = Field(ge=0)
    project_state: str
    memories: list[SnapshotMemoryItem]
    relations: list[SnapshotRelationItem]
    snapshot_digest: str = Field(min_length=64, max_length=64)


class HybridSearchRequest(BaseModel):
    """Optional hybrid search payload carrying a local query vector and model metadata."""

    query: str = Field(min_length=1, max_length=512)
    component: str | None = Field(default=None, max_length=128)
    task: str | None = Field(default=None, max_length=128)
    author: str | None = Field(default=None, max_length=128)
    type: str | None = Field(default=None, max_length=64)
    since: str | None = Field(default=None, max_length=64)
    until: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=20, ge=1, le=100)
    query_vector: list[float] | None = Field(default=None, max_length=4096)
    model_name: str | None = Field(default=None, max_length=128)
    model_revision: str | None = Field(default=None, max_length=64)
    dimensions: int | None = Field(default=None, ge=1, le=4096)


class HybridSearchResponse(BaseModel):
    """Hybrid search response reporting whether RRF ran or fell back to textual search."""

    query: str
    source: str
    project_id: UUID
    generation: int
    applied_rev: int
    server_head: int | None
    hybrid_used: bool
    fallback_reason: str | None
    hits: list[SearchHitResponse]
