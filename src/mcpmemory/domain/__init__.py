"""Pure domain models, errors and security helpers for MCPMemory."""

from mcpmemory.domain.errors import (
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from mcpmemory.domain.models import (
    AuthenticatedPrincipal,
    Project,
    ProjectMember,
    ProjectState,
    Role,
    UserStatus,
    WorkspaceSummary,
    validate_slug,
    validate_username,
)
from mcpmemory.domain.operations import (
    MemoryEvent,
    MemoryPayload,
    MemoryState,
    MemoryType,
    OperationKind,
    OperationReceipt,
    ProjectSyncStatus,
    SubmitOperationCommand,
    compute_operation_fingerprint,
)
from mcpmemory.domain.tokens import (
    TOKEN_PREFIX,
    GeneratedToken,
    generate_personal_access_token,
    hash_personal_access_token,
)

__all__ = [
    "TOKEN_PREFIX",
    "AuthenticatedPrincipal",
    "AuthenticationError",
    "ConflictError",
    "DomainError",
    "GeneratedToken",
    "MemoryEvent",
    "MemoryPayload",
    "MemoryState",
    "MemoryType",
    "NotFoundError",
    "OperationKind",
    "OperationReceipt",
    "PermissionDeniedError",
    "Project",
    "ProjectMember",
    "ProjectState",
    "ProjectSyncStatus",
    "Role",
    "SubmitOperationCommand",
    "UserStatus",
    "ValidationDomainError",
    "WorkspaceSummary",
    "compute_operation_fingerprint",
    "generate_personal_access_token",
    "hash_personal_access_token",
    "validate_slug",
    "validate_username",
]
