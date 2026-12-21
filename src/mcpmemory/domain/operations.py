"""Domain models and canonical fingerprinting for append-only memory operations."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from mcpmemory.domain.errors import ValidationDomainError

MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 65_536
MAX_COMPONENTS = 32
MAX_COMPONENT_LENGTH = 64
MAX_METADATA_LENGTH = 128


class MemoryType(StrEnum):
    """Supported memory record categories."""

    NOTE = "note"
    DECISION = "decision"
    HANDOFF = "handoff"
    TASK = "task"
    TEST = "test"
    COMPONENT = "component"
    FIX = "fix"


class OperationKind(StrEnum):
    """Supported operation kinds on the append-only project log."""

    CREATE = "create"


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


@dataclass(frozen=True)
class MemoryPayload:
    """Validated content payload attached to a memory operation."""

    memory_type: MemoryType
    title: str
    body: str
    components: tuple[str, ...] = ()
    task: str | None = None
    branch: str | None = None
    commit: str | None = None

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
        if len(self.components) > MAX_COMPONENTS:
            raise ValidationDomainError(
                "invalid_payload",
                f"At most {MAX_COMPONENTS} components are allowed.",
            )
        normalized_components: list[str] = []
        seen: set[str] = set()
        for raw in self.components:
            comp = raw.strip()
            if not comp or len(comp) > MAX_COMPONENT_LENGTH:
                raise ValidationDomainError(
                    "invalid_payload",
                    f"Each component must be between 1 and {MAX_COMPONENT_LENGTH} characters.",
                )
            if comp not in seen:
                seen.add(comp)
                normalized_components.append(comp)
        return MemoryPayload(
            memory_type=self.memory_type,
            title=title,
            body=self.body,
            components=tuple(normalized_components),
            task=_normalize_optional_field(
                self.task, field_name="task", max_length=MAX_METADATA_LENGTH
            ),
            branch=_normalize_optional_field(
                self.branch, field_name="branch", max_length=MAX_METADATA_LENGTH
            ),
            commit=_normalize_optional_field(
                self.commit, field_name="commit", max_length=MAX_METADATA_LENGTH
            ),
        )

    def to_canonical_dict(self) -> dict[str, object]:
        """Serialize payload into a deterministic JSON-compatible mapping."""
        norm = self.normalized()
        return {
            "type": norm.memory_type.value,
            "title": norm.title,
            "body": norm.body,
            "components": list(norm.components),
            "task": norm.task,
            "branch": norm.branch,
            "commit": norm.commit,
        }


@dataclass(frozen=True)
class SubmitOperationCommand:
    """Validated command to append an operation to a project log."""

    operation_id: UUID
    generation: int
    base_rev: int
    kind: OperationKind
    memory_id: UUID
    payload: MemoryPayload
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
        if self.kind is OperationKind.CREATE and self.expected_version is not None:
            raise ValidationDomainError(
                "invalid_expected_version",
                "expected_version must be null for create operations.",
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
        "payload": validated.payload.to_canonical_dict(),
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
