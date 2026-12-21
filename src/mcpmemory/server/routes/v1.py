"""Version 1 HTTP endpoints for authenticated identity and project management."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import Engine

from mcpmemory.domain.models import AuthenticatedPrincipal, Project, ProjectMember
from mcpmemory.server.auth import get_current_principal
from mcpmemory.server.db import user_transaction
from mcpmemory.server.repositories import projects as projects_repo
from mcpmemory.server.schemas import (
    CreateProjectRequest,
    MeResponse,
    ProjectMemberResponse,
    ProjectResponse,
    UpsertProjectMemberRequest,
    WorkspaceResponse,
)

router = APIRouter(prefix="/v1", tags=["v1"])


def _get_engine(request: Request) -> Engine:
    engine: Engine = request.app.state.engine
    return engine


def _to_project_response(project: Project) -> ProjectResponse:
    return ProjectResponse(
        id=project.id,
        workspace_id=project.workspace_id,
        workspace_slug=project.workspace_slug,
        slug=project.slug,
        name=project.name,
        state=project.state,
        generation=project.generation,
        head_rev=project.head_rev,
        role=project.role,
        created_by=project.created_by,
        created_at=project.created_at,
        updated_at=project.updated_at,
    )


def _to_member_response(member: ProjectMember) -> ProjectMemberResponse:
    return ProjectMemberResponse(
        project_id=member.project_id,
        user_id=member.user_id,
        username=member.username,
        display_name=member.display_name,
        role=member.role,
        created_at=member.created_at,
    )


@router.get("/me", response_model=MeResponse)
def get_me(
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> MeResponse:
    with user_transaction(engine, principal.user_id) as connection:
        workspaces = projects_repo.list_user_workspaces(connection, principal.user_id)
    return MeResponse(
        user_id=principal.user_id,
        username=principal.username,
        display_name=principal.display_name,
        workspaces=[
            WorkspaceResponse(id=w.id, slug=w.slug, name=w.name, role=w.role) for w in workspaces
        ],
    )


@router.get("/projects", response_model=list[ProjectResponse])
def list_projects(
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    workspace_id: Annotated[UUID | None, Query()] = None,
) -> list[ProjectResponse]:
    with user_transaction(engine, principal.user_id) as connection:
        projects = projects_repo.list_projects(
            connection,
            principal.user_id,
            workspace_id=workspace_id,
        )
    return [_to_project_response(project) for project in projects]


@router.post("/projects", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def create_project(
    payload: CreateProjectRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ProjectResponse:
    with user_transaction(engine, principal.user_id) as connection:
        project = projects_repo.create_project(
            connection,
            principal.user_id,
            slug=payload.slug,
            name=payload.name,
            workspace_id=payload.workspace_id,
        )
    return _to_project_response(project)


@router.get("/projects/{project_id}", response_model=ProjectResponse)
def get_project(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ProjectResponse:
    with user_transaction(engine, principal.user_id) as connection:
        project = projects_repo.get_project(connection, principal.user_id, project_id)
    return _to_project_response(project)


@router.get("/projects/{project_id}/members", response_model=list[ProjectMemberResponse])
def list_project_members(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> list[ProjectMemberResponse]:
    with user_transaction(engine, principal.user_id) as connection:
        members = projects_repo.list_project_members(connection, principal.user_id, project_id)
    return [_to_member_response(member) for member in members]


@router.put(
    "/projects/{project_id}/members/{username}",
    response_model=ProjectMemberResponse,
)
def upsert_project_member(
    project_id: UUID,
    username: str,
    payload: UpsertProjectMemberRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ProjectMemberResponse:
    with user_transaction(engine, principal.user_id) as connection:
        member = projects_repo.upsert_project_member(
            connection,
            principal.user_id,
            project_id=project_id,
            username=username,
            role=payload.role,
        )
    return _to_member_response(member)
