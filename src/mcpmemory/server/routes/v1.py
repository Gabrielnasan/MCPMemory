"""Version 1 HTTP endpoints for authenticated identity and project management."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import PlainTextResponse, StreamingResponse
from sqlalchemy import Engine

from mcpmemory.domain.errors import DomainError
from mcpmemory.domain.models import AuthenticatedPrincipal, Project, ProjectMember
from mcpmemory.domain.operations import MemoryPayload, SubmitOperationCommand
from mcpmemory.graph.models import RelationPayload
from mcpmemory.retrieval.embeddings import EmbeddingModelSpec
from mcpmemory.retrieval.text_search import SearchFilters
from mcpmemory.server import worker as worker_mod
from mcpmemory.server.auth import get_current_principal
from mcpmemory.server.db import user_transaction
from mcpmemory.server.repositories import embeddings as embeddings_repo
from mcpmemory.server.repositories import graph as graph_repo
from mcpmemory.server.repositories import lifecycle as lifecycle_repo
from mcpmemory.server.repositories import operations as operations_repo
from mcpmemory.server.repositories import portability as portability_repo
from mcpmemory.server.repositories import projects as projects_repo
from mcpmemory.server.repositories import search as search_repo
from mcpmemory.server.repositories import snapshot as snapshot_repo
from mcpmemory.server.schemas import (
    CreateProjectRequest,
    EventPageResponse,
    EventPayloadResponse,
    HybridSearchRequest,
    HybridSearchResponse,
    ImpactedNodeResponse,
    ImpactPathResponse,
    ImpactResponse,
    ImpactStepResponse,
    InboxAckRequest,
    JsonlImportRequest,
    JsonlImportResponse,
    LifecycleActionResponse,
    LifecycleConfirmRequest,
    MemoryDetailResponse,
    MemoryEventResponse,
    MeResponse,
    OperationReceiptResponse,
    ProjectMemberResponse,
    ProjectResponse,
    ProjectSnapshotResponse,
    ProjectStatusResponse,
    RelationPayloadSchema,
    RelationResponse,
    RelationsListResponse,
    SearchHitResponse,
    SearchResponse,
    SnapshotMemoryItem,
    SnapshotRelationItem,
    SubmitOperationRequest,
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


@router.delete("/projects/{project_id}/members/{username}", status_code=status.HTTP_200_OK)
def remove_project_member(
    project_id: UUID,
    username: str,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> dict[str, str]:
    with user_transaction(engine, principal.user_id) as connection:
        removed_user_id = lifecycle_repo.remove_project_member(
            connection,
            principal.user_id,
            project_id=project_id,
            username=username,
        )
    return {
        "project_id": str(project_id),
        "removed_user_id": str(removed_user_id),
        "username": username,
    }


def _to_lifecycle_response(res: lifecycle_repo.LifecycleActionResult) -> LifecycleActionResponse:
    return LifecycleActionResponse(
        project_id=res.project_id,
        slug=res.slug,
        action=res.action,
        state=res.state,
        generation=res.generation,
        head_rev=res.head_rev,
        discarded_jobs=res.discarded_jobs,
        purged_versions=res.purged_versions,
    )


@router.post("/projects/{project_id}/archive", response_model=LifecycleActionResponse)
def archive_project(
    project_id: UUID,
    payload: LifecycleConfirmRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> LifecycleActionResponse:
    with user_transaction(engine, principal.user_id) as connection:
        res = lifecycle_repo.archive_project(
            connection,
            principal.user_id,
            project_id=project_id,
            confirm_name=payload.confirm_name,
            confirm_project_id=payload.confirm_project_id,
        )
    return _to_lifecycle_response(res)


@router.post("/projects/{project_id}/restore", response_model=LifecycleActionResponse)
def restore_project(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> LifecycleActionResponse:
    with user_transaction(engine, principal.user_id) as connection:
        res = lifecycle_repo.restore_project(
            connection,
            principal.user_id,
            project_id=project_id,
        )
    return _to_lifecycle_response(res)


@router.post("/projects/{project_id}/clear", response_model=LifecycleActionResponse)
def clear_project(
    project_id: UUID,
    payload: LifecycleConfirmRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> LifecycleActionResponse:
    with user_transaction(engine, principal.user_id) as connection:
        res = lifecycle_repo.clear_project(
            connection,
            principal.user_id,
            project_id=project_id,
            confirm_name=payload.confirm_name,
            confirm_project_id=payload.confirm_project_id,
        )
    return _to_lifecycle_response(res)


@router.post("/projects/{project_id}/delete", response_model=LifecycleActionResponse)
def delete_project(
    project_id: UUID,
    payload: LifecycleConfirmRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> LifecycleActionResponse:
    with user_transaction(engine, principal.user_id) as connection:
        res = lifecycle_repo.delete_project(
            connection,
            principal.user_id,
            project_id=project_id,
            confirm_name=payload.confirm_name,
            confirm_project_id=payload.confirm_project_id,
        )
    return _to_lifecycle_response(res)


@router.get("/projects/{project_id}/export")
def export_project(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> PlainTextResponse:
    with user_transaction(engine, principal.user_id) as connection:
        records = portability_repo.export_project_jsonl(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
        )
    return PlainTextResponse(
        content=portability_repo.format_jsonl(records),
        media_type="application/x-ndjson",
    )


@router.post("/projects/{project_id}/import", response_model=JsonlImportResponse)
def import_project(
    project_id: UUID,
    payload: JsonlImportRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> JsonlImportResponse:
    records = portability_repo.parse_jsonl(payload.jsonl)
    with user_transaction(engine, principal.user_id) as connection:
        report = portability_repo.import_project_jsonl(
            connection,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            project_id=project_id,
            records=records,
        )
    return JsonlImportResponse(
        imported_memories=report.imported_memories,
        imported_relations=report.imported_relations,
        orphan_relations=list(report.orphan_relations),
        id_map=report.id_map,
    )


@router.get("/inbox")
def get_inbox(
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    project_id: Annotated[UUID | None, Query()] = None,
    unread_only: Annotated[bool, Query()] = True,
) -> dict[str, Any]:
    with user_transaction(engine, principal.user_id) as connection:
        items = worker_mod.list_user_inbox(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            unread_only=unread_only,
        )
    return {"notifications": items}


@router.post("/inbox/ack")
def ack_inbox(
    payload: InboxAckRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> dict[str, int]:
    with user_transaction(engine, principal.user_id) as connection:
        updated = worker_mod.ack_user_inbox(
            connection,
            user_id=principal.user_id,
            notification_ids=payload.notification_ids,
        )
    return {"acknowledged": updated}


@router.get("/projects/{project_id}/stream")
async def stream_project_revisions(
    project_id: UUID,
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    generation: Annotated[int, Query(ge=1)],
    after: Annotated[int, Query(ge=0)] = 0,
    max_events: Annotated[int, Query(ge=1, le=100)] = 10,
    poll_interval_ms: Annotated[int, Query(ge=50, le=5000)] = 250,
    max_seconds: Annotated[float, Query(ge=0.1, le=60.0)] = 15.0,
) -> StreamingResponse:
    # Validate initial membership before opening the SSE stream.
    with user_transaction(engine, principal.user_id) as connection:
        initial = operations_repo.get_project_status(
            connection, user_id=principal.user_id, project_id=project_id
        )

    async def _event_generator() -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_seconds
        last_sent = after
        emitted = 0

        if initial.generation != generation:
            data = json.dumps({"project_id": str(project_id), "reason": "generation_mismatch"})
            yield f"event: revoked\ndata: {data}\n\n"
            return

        while emitted < max_events and loop.time() < deadline:
            if await request.is_disconnected():
                return
            try:
                with user_transaction(engine, principal.user_id) as connection:
                    cur = operations_repo.get_project_status(
                        connection, user_id=principal.user_id, project_id=project_id
                    )
            except DomainError as exc:
                data = json.dumps({"project_id": str(project_id), "reason": exc.code})
                yield f"event: revoked\ndata: {data}\n\n"
                return

            if cur.generation != generation:
                data = json.dumps({"project_id": str(project_id), "reason": "generation_mismatch"})
                yield f"event: revoked\ndata: {data}\n\n"
                return

            if cur.head_rev > last_sent:
                last_sent = cur.head_rev
                payload_json = json.dumps(
                    {
                        "project_id": str(project_id),
                        "generation": cur.generation,
                        "rev": cur.head_rev,
                    }
                )
                yield f"event: revision\ndata: {payload_json}\n\n"
                emitted += 1
                if emitted >= max_events:
                    return
            await asyncio.sleep(poll_interval_ms / 1000.0)

    return StreamingResponse(_event_generator(), media_type="text/event-stream")


@router.get("/projects/{project_id}/status", response_model=ProjectStatusResponse)
def get_project_status(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ProjectStatusResponse:
    with user_transaction(engine, principal.user_id) as connection:
        sync_status = operations_repo.get_project_status(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
        )
    return ProjectStatusResponse(
        project_id=sync_status.project_id,
        slug=sync_status.slug,
        state=sync_status.state,
        generation=sync_status.generation,
        head_rev=sync_status.head_rev,
        role=sync_status.role,
    )


@router.post(
    "/projects/{project_id}/operations",
    response_model=OperationReceiptResponse,
    status_code=status.HTTP_201_CREATED,
)
def submit_operation(
    project_id: UUID,
    payload: SubmitOperationRequest,
    response: Response,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> OperationReceiptResponse:
    op_payload: MemoryPayload | None = None
    if payload.payload is not None:
        rel_payload = (
            RelationPayload(
                source_id=payload.payload.relation.source_id,
                source_version=payload.payload.relation.source_version,
                relation_type=payload.payload.relation.relation_type,
                target_id=payload.payload.relation.target_id,
                target_version=payload.payload.relation.target_version,
                evidence=payload.payload.relation.evidence,
            )
            if payload.payload.relation is not None
            else None
        )
        op_payload = MemoryPayload(
            memory_type=payload.payload.type,
            title=payload.payload.title,
            body=payload.payload.body,
            components=tuple(payload.payload.components),
            task=payload.payload.task,
            branch=payload.payload.branch,
            commit=payload.payload.commit,
            exclusive_key=payload.payload.exclusive_key,
            source_refs=tuple(payload.payload.source_refs),
            relation=rel_payload,
        )
    command = SubmitOperationCommand(
        operation_id=payload.operation_id,
        generation=payload.generation,
        base_rev=payload.base_rev,
        kind=payload.kind,
        memory_id=payload.memory_id,
        expected_version=payload.expected_version,
        payload=op_payload,
    )
    with user_transaction(engine, principal.user_id) as connection:
        receipt = operations_repo.submit_operation(
            connection,
            actor_user_id=principal.user_id,
            actor_username=principal.username,
            project_id=project_id,
            command=command,
        )
    if receipt.is_replay:
        response.status_code = status.HTTP_200_OK
    return OperationReceiptResponse(
        operation_id=receipt.operation_id,
        generation=receipt.generation,
        event_rev=receipt.event_rev,
        item_version=receipt.item_version,
        head_at_commit=receipt.head_at_commit,
        previous_head=receipt.previous_head,
        behind_at_submit=receipt.behind_at_submit,
        sync_required=receipt.sync_required,
    )


@router.get("/projects/{project_id}/memories/{memory_id}", response_model=MemoryDetailResponse)
def get_memory(
    project_id: UUID,
    memory_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> MemoryDetailResponse:
    with user_transaction(engine, principal.user_id) as connection:
        detail = operations_repo.get_memory(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            memory_id=memory_id,
        )
    return MemoryDetailResponse(
        project_id=detail.project_id,
        generation=detail.generation,
        memory_id=detail.memory_id,
        current_version=detail.current_version,
        state=detail.state.value,
        type=detail.memory_type,
        exclusive_key=detail.exclusive_key,
        created_by=detail.created_by,
        author_username=detail.author_username,
        created_rev=detail.created_rev,
        updated_rev=detail.updated_rev,
        title=detail.title,
        body=detail.body,
        components=list(detail.components),
        task=detail.task,
        branch=detail.branch,
        commit=detail.commit,
        source_refs=list(detail.source_refs),
        relation=(
            RelationPayloadSchema(
                source_id=detail.relation.source_id,
                source_version=detail.relation.source_version,
                relation_type=detail.relation.relation_type,
                target_id=detail.relation.target_id,
                target_version=detail.relation.target_version,
                evidence=detail.relation.evidence,
            )
            if detail.relation is not None
            else None
        ),
        purged_at=detail.purged_at,
        created_at=detail.created_at,
        updated_at=detail.updated_at,
    )


@router.get(
    "/projects/{project_id}/memories/{memory_id}/relations",
    response_model=RelationsListResponse,
)
def get_memory_relations(
    project_id: UUID,
    memory_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    direction: Annotated[str, Query()] = "both",
    relation_type: Annotated[str | None, Query(alias="type")] = None,
) -> RelationsListResponse:
    with user_transaction(engine, principal.user_id) as connection:
        gen, head_rev, relations = graph_repo.get_relations(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            memory_id=memory_id,
            direction=direction,
            relation_type=relation_type,
        )
    msg = (
        "nenhuma dependência registrada"
        if not relations
        else f"{len(relations)} vínculo(s) confirmado(s)."
    )
    return RelationsListResponse(
        project_id=project_id,
        generation=gen,
        memory_id=memory_id,
        direction=direction,
        relation_type=relation_type.upper() if relation_type else None,
        applied_rev=head_rev,
        relations=[
            RelationResponse(
                relation_id=r.relation_id,
                current_version=r.current_version,
                source_id=r.source_id,
                source_version=r.source_version,
                source_title=r.source_title,
                source_type=r.source_type,
                relation_type=r.relation_type.value,
                target_id=r.target_id,
                target_version=r.target_version,
                target_title=r.target_title,
                target_type=r.target_type,
                evidence=r.evidence,
                author_username=r.author_username,
                event_rev=r.event_rev,
                state=r.state.value,
            )
            for r in relations
        ],
        message=msg,
    )


@router.get(
    "/projects/{project_id}/memories/{memory_id}/impact",
    response_model=ImpactResponse,
)
def get_memory_impact(
    project_id: UUID,
    memory_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ImpactResponse:
    with user_transaction(engine, principal.user_id) as connection:
        result = graph_repo.get_impact(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            memory_id=memory_id,
        )
    return ImpactResponse(
        project_id=result.project_id,
        generation=result.generation,
        memory_id=result.root_memory_id,
        max_hops=result.max_hops,
        applied_rev=result.applied_rev,
        truncated=result.truncated,
        impacted=[
            ImpactedNodeResponse(
                memory_id=node.memory_id,
                title=node.title,
                type=node.memory_type,
                current_version=node.current_version,
                min_hops=node.min_hops,
                paths=[
                    ImpactPathResponse(
                        steps=[
                            ImpactStepResponse(
                                relation_id=s.relation_id,
                                relation_type=s.relation_type.value,
                                from_id=s.from_id,
                                to_id=s.to_id,
                                to_title=s.to_title,
                                to_type=s.to_type,
                                to_version=s.to_version,
                                evidence=s.evidence,
                                event_rev=s.event_rev,
                            )
                            for s in p.steps
                        ]
                    )
                    for p in node.paths
                ],
            )
            for node in result.impacted
        ],
        message=result.message,
    )


@router.get("/projects/{project_id}/search", response_model=SearchResponse)
def search_memories(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    q: Annotated[str, Query(min_length=1, max_length=256)],
    component: Annotated[str | None, Query(max_length=128)] = None,
    task: Annotated[str | None, Query(max_length=128)] = None,
    author: Annotated[str | None, Query(max_length=128)] = None,
    memory_type: Annotated[str | None, Query(alias="type", max_length=64)] = None,
    since: Annotated[str | None, Query(max_length=64)] = None,
    until: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SearchResponse:
    filters = SearchFilters(
        query=q,
        component=component,
        task=task,
        author=author,
        memory_type=memory_type,
        since=since,
        until=until,
        limit=limit,
    )
    with user_transaction(engine, principal.user_id) as connection:
        result = search_repo.search_project_memories(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            filters=filters,
        )
    return SearchResponse(
        query=result.query,
        source=result.source,
        project_id=result.project_id,
        generation=result.generation,
        applied_rev=result.applied_rev,
        server_head=result.server_head,
        hits=[
            SearchHitResponse(
                visibility=h.visibility,
                source=h.source,
                memory_id=h.memory_id,
                title=h.title,
                snippet=h.snippet,
                type=h.memory_type,
                author_username=h.author_username,
                components=list(h.components),
                task=h.task,
                branch=h.branch,
                commit=h.commit,
                version=h.current_version,
                rev=h.event_rev,
                applied_rev=h.applied_rev,
                match_reason=h.match_reason,
                tier=h.tier,
                rank_score=h.rank_score,
                updated_at=h.updated_at,
            )
            for h in result.hits
        ],
    )


@router.post("/projects/{project_id}/search/hybrid", response_model=HybridSearchResponse)
def hybrid_search_memories(
    project_id: UUID,
    payload: HybridSearchRequest,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> HybridSearchResponse:
    filters = SearchFilters(
        query=payload.query,
        component=payload.component,
        task=payload.task,
        author=payload.author,
        memory_type=payload.type,
        since=payload.since,
        until=payload.until,
        limit=payload.limit,
    )
    spec: EmbeddingModelSpec | None = None
    if (
        payload.query_vector is not None
        and payload.model_name
        and payload.model_revision
        and payload.dimensions is not None
    ):
        spec = EmbeddingModelSpec(
            model_name=payload.model_name,
            model_revision=payload.model_revision,
            dimensions=payload.dimensions,
            normalized=True,
        )
    with user_transaction(engine, principal.user_id) as connection:
        result, hybrid_used, fallback_reason = embeddings_repo.hybrid_search_project_memories(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            filters=filters,
            query_vector=payload.query_vector,
            spec=spec,
        )
    return HybridSearchResponse(
        query=result.query,
        source=result.source,
        project_id=result.project_id,
        generation=result.generation,
        applied_rev=result.applied_rev,
        server_head=result.server_head,
        hybrid_used=hybrid_used,
        fallback_reason=fallback_reason,
        hits=[
            SearchHitResponse(
                visibility=h.visibility,
                source=h.source,
                memory_id=h.memory_id,
                title=h.title,
                snippet=h.snippet,
                type=h.memory_type,
                author_username=h.author_username,
                components=list(h.components),
                task=h.task,
                branch=h.branch,
                commit=h.commit,
                version=h.current_version,
                rev=h.event_rev,
                applied_rev=h.applied_rev,
                match_reason=h.match_reason,
                tier=h.tier,
                rank_score=h.rank_score,
                updated_at=h.updated_at,
            )
            for h in result.hits
        ],
    )


@router.get("/projects/{project_id}/snapshot", response_model=ProjectSnapshotResponse)
def get_project_snapshot(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
) -> ProjectSnapshotResponse:
    with user_transaction(engine, principal.user_id) as connection:
        snap = snapshot_repo.export_consistent_snapshot(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
        )
    return ProjectSnapshotResponse(
        project_id=snap.project_id,
        generation=snap.generation,
        snapshot_rev=snap.snapshot_rev,
        project_state=snap.project_state,
        memories=[SnapshotMemoryItem.model_validate(item) for item in snap.memories],
        relations=[SnapshotRelationItem.model_validate(item) for item in snap.relations],
        snapshot_digest=snap.snapshot_digest,
    )


@router.get("/projects/{project_id}/events", response_model=EventPageResponse)
def list_events(
    project_id: UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    engine: Annotated[Engine, Depends(_get_engine)],
    generation: Annotated[int, Query(ge=1)],
    after: Annotated[int, Query(ge=0)] = 0,
    until: Annotated[int | None, Query(ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> EventPageResponse:
    with user_transaction(engine, principal.user_id) as connection:
        events, resolved_until, next_after, has_more = operations_repo.list_events(
            connection,
            user_id=principal.user_id,
            project_id=project_id,
            generation=generation,
            after=after,
            until=until,
            limit=limit,
        )
    return EventPageResponse(
        project_id=project_id,
        generation=generation,
        after=after,
        until=resolved_until,
        next_after=next_after,
        has_more=has_more,
        events=[
            MemoryEventResponse(
                rev=event.rev,
                generation=event.generation,
                operation_id=event.operation_id,
                kind=event.kind,
                actor_id=event.actor_id,
                actor_username=event.actor_username,
                memory_id=event.memory_id,
                item_version=event.item_version,
                base_rev=event.base_rev,
                purged_at=event.purged_at,
                created_at=event.created_at,
                payload=EventPayloadResponse(
                    type=event.memory_type,
                    title=event.title,
                    body=event.body,
                    components=list(event.components),
                    task=event.task,
                    branch=event.branch,
                    commit=event.commit,
                    exclusive_key=event.exclusive_key,
                    source_refs=list(event.source_refs),
                    relation=(
                        RelationPayloadSchema(
                            source_id=event.relation.source_id,
                            source_version=event.relation.source_version,
                            relation_type=event.relation.relation_type,
                            target_id=event.relation.target_id,
                            target_version=event.relation.target_version,
                            evidence=event.relation.evidence,
                        )
                        if event.relation is not None
                        else None
                    ),
                ),
            )
            for event in events
        ],
    )
