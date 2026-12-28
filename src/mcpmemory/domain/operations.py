"""Domain models and canonical fingerprinting for append-only memory operations."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from mcpmemory.domain.errors import ValidationDomainError
from mcpmemory.graph.models import RelationPayload

MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 65_536
MAX_COMPONENTS = 32
MAX_COMPONENT_LENGTH = 64
MAX_METADATA_LENGTH = 128
MAX_EXCLUSIVE_KEY_LENGTH = 128
MAX_SOURCE_REFS = 32
MAX_SOURCE_REF_LENGTH = 128

EXCLUSIVE_KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:/-]{1,127}$")


class MemoryType(StrEnum):
    """Supported memory record categories."""

    NOTE = "note"
    DECISION = "decision"
    HANDOFF = "handoff"
    TASK = "task"
    TEST = "test"
    COMPONENT = "component"
    FIX = "fix"
    RELATION = "relation"


class OperationKind(StrEnum):
    """Supported operation kinds on the append-only project log."""

    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class MemoryState(StrEnum):
    """Lifecycle state of a memory projection."""

    ACTIVE = "active"
    DELETED = "deleted"


def _normalize_optional_field(value: str | None, *, field_name: str, max_length: int) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > max_length:
        raise ValidationDomainError(
            "invalid_payload",
            f"Field {field_name!r} exceeds maximum length of {max_length} characters.",
        )
    return stripped


def normalize_exclusive_key(value: str | None) -> str | None:
    """Normalize and validate an optional exclusive decision/interface key."""
    if value is None:
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if len(normalized) > MAX_EXCLUSIVE_KEY_LENGTH or not EXCLUSIVE_KEY_PATTERN.fullmatch(
        normalized
    ):
        raise ValidationDomainError(
            "invalid_exclusive_key",
            "exclusive_key must be 2 to 128 characters, start with a lowercase letter "
            "or digit, and contain only lowercase letters, digits, '_', '.', ':', '/' or '-'.",
        )
    return normalized


def _normalize_string_list(
    values: tuple[str, ...],
    *,
    field_name: str,
    max_items: int,
    max_item_length: int,
) -> tuple[str, ...]:
    if len(values) > max_items:
        raise ValidationDomainError(
            "invalid_payload",
            f"At most {max_items} {field_name} are allowed.",
        )
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = raw.strip()
        if not item or len(item) > max_item_length:
            raise ValidationDomainError(
                "invalid_payload",
                f"Each entry in {field_name} must be between 1 and {max_item_length} characters.",
            )
        if item not in seen:
            seen.add(item)
            normalized.append(item)
    return tuple(normalized)


@dataclass(frozen=True)
class MemoryPayload:
    """Validated content payload attached to a memory create or update operation."""

    memory_type: MemoryType
    title: str
    body: str
    components: tuple[str, ...] = ()
    task: str | None = None
    branch: str | None = None
    commit: str | None = None
    exclusive_key: str | None = None
    source_refs: tuple[str, ...] = ()
    relation: RelationPayload | None = None

    def normalized(self) -> "MemoryPayload":
        """Validate bounds and return a canonically normalized copy."""
        title = self.title.strip()
        if not title or len(title) > MAX_TITLE_LENGTH:
            raise ValidationDomainError(
                "invalid_payload",
                f"Title must be between 1 and {MAX_TITLE_LENGTH} characters.",
            )
        if not self.body or len(self.body) > MAX_BODY_LENGTH:
            raise ValidationDomainError(
                "invalid_payload",
                f"Body must be between 1 and {MAX_BODY_LENGTH} characters.",
            )
        if self.memory_type is MemoryType.RELATION:
            if self.relation is None:
                raise ValidationDomainError(
                    "invalid_relation_payload",
                    "relation payload is required when type is 'relation'.",
                )
            norm_relation: RelationPayload | None = self.relation.normalized()
        else:
            if self.relation is not None:
                raise ValidationDomainError(
                    "invalid_relation_payload",
                    "relation payload is only allowed when type is 'relation'.",
                )
            norm_relation = None
        return MemoryPayload(
            memory_type=self.memory_type,
            title=title,
            body=self.body,
            components=_normalize_string_list(
                self.components,
                field_name="components",
                max_items=MAX_COMPONENTS,
                max_item_length=MAX_COMPONENT_LENGTH,
            ),
            task=_normalize_optional_field(
                self.task, field_name="task", max_length=MAX_METADATA_LENGTH
            ),
            branch=_normalize_optional_field(
                self.branch, field_name="branch", max_length=MAX_METADATA_LENGTH
            ),
            commit=_normalize_optional_field(
                self.commit, field_name="commit", max_length=MAX_METADATA_LENGTH
            ),
            exclusive_key=normalize_exclusive_key(self.exclusive_key),
            source_refs=_normalize_string_list(
                self.source_refs,
                field_name="source_refs",
                max_items=MAX_SOURCE_REFS,
                max_item_length=MAX_SOURCE_REF_LENGTH,
            ),
            relation=norm_relation,
        )

    def to_canonical_dict(self) -> dict[str, object]:
        """Serialize payload into a deterministic JSON-compatible mapping."""
        norm = self.normalized()
        data: dict[str, object] = {
            "type": norm.memory_type.value,
            "title": norm.title,
            "body": norm.body,
            "components": list(norm.components),
            "task": norm.task,
            "branch": norm.branch,
            "commit": norm.commit,
            "exclusive_key": norm.exclusive_key,
            "source_refs": list(norm.source_refs),
        }
        # Only emit `relation` when present so non-relation SHA-256 fingerprints stay identical.
        if norm.relation is not None:
            data["relation"] = norm.relation.to_canonical_dict()
        return data


@dataclass(frozen=True)
class SubmitOperationCommand:
    """Validated command to append a create, update or delete operation to a project log."""

    operation_id: UUID
    generation: int
    base_rev: int
    kind: OperationKind
    memory_id: UUID
    payload: MemoryPayload | None = None
    expected_version: int | None = None

    def validate(self) -> "SubmitOperationCommand":
        """Enforce structural invariants before entering the database transaction."""
        if self.generation < 1:
            raise ValidationDomainError(
                "invalid_generation",
                "Generation must be greater than or equal to 1.",
            )
        if self.base_rev < 0:
            raise ValidationDomainError(
                "invalid_base_rev",
                "base_rev must be greater than or equal to 0.",
            )
        if self.kind is OperationKind.CREATE:
            if self.expected_version is not None:
                raise ValidationDomainError(
                    "invalid_expected_version",
                    "expected_version must be null for create operations.",
                )
            if self.payload is None:
                raise ValidationDomainError(
                    "invalid_payload",
                    "payload is required for create operations.",
                )
            return SubmitOperationCommand(
                operation_id=self.operation_id,
                generation=self.generation,
                base_rev=self.base_rev,
                kind=self.kind,
                memory_id=self.memory_id,
                payload=self.payload.normalized(),
                expected_version=None,
            )

        if self.expected_version is None or self.expected_version < 1:
            raise ValidationDomainError(
                "invalid_expected_version",
                f"expected_version >= 1 is required for {self.kind.value} operations.",
            )

        if self.kind is OperationKind.UPDATE:
            if self.payload is None:
                raise ValidationDomainError(
                    "invalid_payload",
                    "payload is required for update operations.",
                )
            return SubmitOperationCommand(
                operation_id=self.operation_id,
                generation=self.generation,
                base_rev=self.base_rev,
                kind=self.kind,
                memory_id=self.memory_id,
                payload=self.payload.normalized(),
                expected_version=self.expected_version,
            )

        # OperationKind.DELETE
        if self.payload is not None:
            raise ValidationDomainError(
                "invalid_payload",
                "payload must be null for delete operations.",
            )
        return SubmitOperationCommand(
            operation_id=self.operation_id,
            generation=self.generation,
            base_rev=self.base_rev,
            kind=self.kind,
            memory_id=self.memory_id,
            payload=None,
            expected_version=self.expected_version,
        )


def compute_operation_fingerprint(command: SubmitOperationCommand) -> str:
    """Compute canonical SHA-256 digest of a command for strict idempotency checks."""
    validated = command.validate()
    canonical = {
        "operation_id": str(validated.operation_id),
        "generation": validated.generation,
        "base_rev": validated.base_rev,
        "kind": validated.kind.value,
        "memory_id": str(validated.memory_id),
        "expected_version": validated.expected_version,
        "payload": validated.payload.to_canonical_dict() if validated.payload is not None else None,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OperationReceipt:
    """Minimal acknowledgement returned after committing (or replaying) an operation."""

    operation_id: UUID
    generation: int
    event_rev: int
    item_version: int
    head_at_commit: int
    previous_head: int
    behind_at_submit: bool
    sync_required: bool
    is_replay: bool = False


@dataclass(frozen=True)
class ProjectSyncStatus:
    """Current revision state of a project visible to the caller."""

    project_id: UUID
    slug: str
    state: str
    generation: int
    head_rev: int
    role: str


@dataclass(frozen=True)
class MemoryEvent:
    """Ordered project event containing versioned content (or purged marker)."""

    rev: int
    generation: int
    operation_id: UUID
    kind: str
    actor_id: UUID
    actor_username: str
    memory_id: UUID
    item_version: int
    base_rev: int
    memory_type: str
    title: str | None
    body: str | None
    components: tuple[str, ...]
    task: str | None
    branch: str | None
    commit: str | None
    purged_at: datetime | None
    created_at: datetime
    relation: RelationPayload | None = None
    exclusive_key: str | None = None
    source_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class MemoryDetail:
    """Current projection of a single shared memory (or content-less tombstone)."""

    project_id: UUID
    generation: int
    memory_id: UUID
    current_version: int
    state: MemoryState
    memory_type: str
    exclusive_key: str | None
    created_by: UUID
    author_username: str
    created_rev: int
    updated_rev: int
    title: str | None
    body: str | None
    components: tuple[str, ...]
    task: str | None
    branch: str | None
    commit: str | None
    source_refs: tuple[str, ...]
    purged_at: datetime | None
    created_at: datetime
    updated_at: datetime
    relation: RelationPayload | None = None
