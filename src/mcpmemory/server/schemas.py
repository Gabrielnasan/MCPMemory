"""Pydantic request and response schemas for v1 identity and project endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from mcpmemory.domain.models import ProjectState, Role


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
