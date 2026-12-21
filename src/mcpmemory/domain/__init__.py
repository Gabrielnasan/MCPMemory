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
    "NotFoundError",
    "PermissionDeniedError",
    "Project",
    "ProjectMember",
    "ProjectState",
    "Role",
    "UserStatus",
    "ValidationDomainError",
    "WorkspaceSummary",
    "generate_personal_access_token",
    "hash_personal_access_token",
    "validate_slug",
    "validate_username",
]
