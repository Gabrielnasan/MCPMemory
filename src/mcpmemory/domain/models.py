"""Core identity, workspace, project and membership domain models."""

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from mcpmemory.domain.errors import ValidationDomainError

SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,62}$")


class Role(StrEnum):
    """Membership role governing read, write and administrative capabilities."""

    READER = "reader"
    COLLABORATOR = "collaborator"
    OWNER = "owner"

    def can_read(self) -> bool:
        """All active membership roles may read project contents."""
        return True

    def can_write(self) -> bool:
        """Collaborators and owners may publish memories and updates."""
        return self in {Role.COLLABORATOR, Role.OWNER}

    def can_administer(self) -> bool:
        """Only owners may manage membership and project lifecycle."""
        return self is Role.OWNER


class UserStatus(StrEnum):
    """Account lifecycle status."""

    ACTIVE = "active"
    DISABLED = "disabled"


class ProjectState(StrEnum):
    """Project lifecycle state."""

    ACTIVE = "active"
    ARCHIVED = "archived"
    DELETED = "deleted"


def validate_slug(value: str) -> str:
    """Validate and normalize a workspace or project slug."""
    normalized = value.strip()
    if not SLUG_PATTERN.fullmatch(normalized):
        msg = (
            "Slug must be 2 to 63 characters, start with a lowercase letter or digit, "
            "and contain only lowercase letters, digits, '-' or '_'."
        )
        raise ValidationDomainError("invalid_slug", msg)
    return normalized


def validate_username(value: str) -> str:
    """Validate and normalize an account username."""
    normalized = value.strip()
    if not USERNAME_PATTERN.fullmatch(normalized):
        msg = (
            "Username must be 2 to 63 characters, start with a lowercase letter or digit, "
            "and contain only lowercase letters, digits, '.', '_' or '-'."
        )
        raise ValidationDomainError("invalid_username", msg)
    return normalized


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    """Identity resolved from a verified personal access token."""

    user_id: UUID
    username: str
    display_name: str
    token_id: UUID


@dataclass(frozen=True)
class WorkspaceSummary:
    """Workspace metadata visible to an authenticated user."""

    id: UUID
    slug: str
    name: str
    role: Role


@dataclass(frozen=True)
class Project:
    """Shared or personal project visible to an authenticated member."""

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


@dataclass(frozen=True)
class ProjectMember:
    """Member entry belonging to a project."""

    project_id: UUID
    user_id: UUID
    username: str
    display_name: str
    role: Role
    created_at: datetime
