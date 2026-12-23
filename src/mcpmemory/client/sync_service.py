"""Client-side application services for solo mode, selective sharing and incremental sync."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import StoredCredentials
from mcpmemory.client.secret_scanner import SecretFinding, scan_memory_for_secrets
from mcpmemory.client.store import (
    LOCAL_ACCOUNT_USERNAME,
    LOCAL_SERVER_KEY,
    BindingMode,
    DirectoryBinding,
    LocalMemoryStore,
    OutboxState,
    SharedEventRecord,
    normalize_workspace_dir,
    resolve_session_id,
)
from mcpmemory.domain.errors import ConflictError, NotFoundError, ValidationDomainError
from mcpmemory.domain.models import Role, validate_slug
from mcpmemory.domain.operations import MemoryPayload

AUDIENCE_PROJECT_MEMBERS = "membros autorizados do projeto"
_SLUG_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")


@dataclass(frozen=True)
class SharePreview:
    """Preview displayed to a human before publishing an immutable approved copy."""

    server_key: str
    account_username: str
    project_id: UUID
    project_slug: str
    project_name: str
    audience: str
    generation: int
    base_rev: int
    note_id: UUID
    payload: MemoryPayload
    secret_findings: tuple[SecretFinding, ...]
    approval_digest: str


@dataclass(frozen=True)
class PublishShareResult:
    """Outcome of publishing an approved snapshot (without advancing `applied_rev`)."""

    operation_id: UUID
    memory_id: UUID
    source_note_id: UUID
    event_rev: int
    head_at_commit: int
    previous_head: int
    applied_rev: int
    behind_at_submit: bool
    sync_required: bool
    pending_count: int
    message: str


@dataclass(frozen=True)
class PullCycleResult:
    """Result of one or more bounded incremental pull cycles."""

    applied_before: int
    applied_after: int
    cycle_until: int
    server_head_after: int
    events_applied: int
    pages_fetched: int
    cycles_executed: int
    more_available: bool
    applied_events: tuple[SharedEventRecord, ...]


@dataclass(frozen=True)
class ReviewSummary:
    """Summary of already-applied changes awaiting human review in a session."""

    session_id: str
    project_slug: str
    applied_rev: int
    reviewed_rev: int | None
    events: tuple[SharedEventRecord, ...]
    concurrent_detected: bool
    message: str


@dataclass(frozen=True)
class ReviewConfirmationResult:
    """Outcome of recording human review confirmation for a session."""

    session_id: str
    reviewed_rev: int
    applied_rev: int
    server_head: int | None
    edit_ready: bool
    reason: str


@dataclass(frozen=True)
class StatusSnapshot:
    """Aggregated local and optional remote status for the bound workspace project."""

    binding: DirectoryBinding
    session_id: str
    applied_rev: int
    reviewed_rev: int | None
    last_known_head: int
    server_head: int | None
    server_state: str | None
    server_role: str | None
    private_notes_count: int
    shared_memories_count: int
    pending_approved_count: int
    pending_sync_count: int
    offline_error: str | None
    edit_ready: bool
    status_label: str


def _derive_local_slug(workspace_dir: Path, explicit_slug: str | None) -> str:
    if explicit_slug is not None:
        return validate_slug(explicit_slug)
    raw = workspace_dir.name.lower().strip()
    cleaned = _SLUG_SANITIZE_RE.sub("-", raw).strip("-_")
    if len(cleaned) < 2:
        return "local-project"
    return validate_slug(cleaned[:63])


def compute_approval_digest(
    *,
    server_key: str,
    account_username: str,
    project_id: UUID,
    generation: int,
    base_rev: int,
    note_id: UUID,
    payload: MemoryPayload,
) -> str:
    """Compute a deterministic 16-char approval code bound to destination and content."""
    canonical = {
        "account_username": account_username,
        "base_rev": base_rev,
        "generation": generation,
        "note_id": str(note_id),
        "payload": payload.to_canonical_dict(),
        "project_id": str(project_id),
        "server_key": server_key,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def init_local_project(
    store: LocalMemoryStore,
    *,
    directory: Path | None = None,
    slug: str | None = None,
    name: str | None = None,
) -> DirectoryBinding:
    """Initialize a standalone local-only SQLite project requiring no server or Docker."""
    workspace_dir = normalize_workspace_dir(directory)
    target_slug = _derive_local_slug(workspace_dir, slug)
    target_name = name.strip() if name and name.strip() else target_slug

    try:
        existing = store.resolve_binding(workspace_dir)
    except NotFoundError:
        existing = None

    if (
        existing is not None
        and existing.workspace_root == str(workspace_dir)
        and existing.mode is BindingMode.LOCAL
    ):
        return existing

    return store.save_binding(
        workspace_root=workspace_dir,
        mode=BindingMode.LOCAL,
        server_key=LOCAL_SERVER_KEY,
        account_username=LOCAL_ACCOUNT_USERNAME,
        project_id=uuid4(),
        project_slug=target_slug,
        project_name=target_name,
        generation=1,
    )


def resolve_remote_project(
    api_client: MemoryApiClient,
    identifier: str,
    *,
    workspace_id: UUID | None = None,
) -> dict[str, Any]:
    """Resolve a remote project by UUID or slug using only authorized endpoints."""
    cleaned = identifier.strip()
    try:
        project_uuid = UUID(cleaned)
    except ValueError:
        projects = api_client.list_projects(workspace_id=workspace_id)
        matches = [proj for proj in projects if str(proj.get("slug")) == cleaned]
        if not matches:
            raise NotFoundError(
                "project_not_found",
                f"Projeto não encontrado ou sem permissão: {cleaned}.",
            ) from None
        if len(matches) > 1:
            raise ConflictError(
                "ambiguous_project_slug",
                "Há mais de um projeto com esse slug em workspaces diferentes. "
                "Informe o UUID ou --workspace-id.",
            ) from None
        return matches[0]
    return api_client.get_project(project_uuid)


def connect_remote_project(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    creds: StoredCredentials,
    *,
    identifier: str,
    directory: Path | None = None,
    workspace_id: UUID | None = None,
) -> tuple[DirectoryBinding, int]:
    """Bind a workspace directory to a remote project without advancing `applied_rev`."""
    workspace_dir = normalize_workspace_dir(directory)
    project = resolve_remote_project(api_client, identifier, workspace_id=workspace_id)
    project_id = UUID(str(project["id"]))
    status = api_client.get_project_status(project_id)
    generation = int(status["generation"])
    head_rev = int(status["head_rev"])

    binding = store.save_binding(
        workspace_root=workspace_dir,
        mode=BindingMode.REMOTE,
        server_key=creds.server_url,
        account_username=creds.username,
        project_id=project_id,
        project_slug=str(project["slug"]),
        project_name=str(project["name"]),
        generation=generation,
    )
    store.update_last_known_head(binding, head_rev)
    return binding, head_rev


def _require_remote_binding(store: LocalMemoryStore, directory: Path | None) -> DirectoryBinding:
    binding = store.resolve_binding(directory)
    if binding.mode is not BindingMode.REMOTE:
        raise ValidationDomainError(
            "remote_project_required",
            "Este projeto está em modo local individual. "
            "Use `mem connect <projeto>` para sincronizar com um servidor remoto.",
        )
    return binding


def prepare_share(
    store: LocalMemoryStore,
    *,
    note_id: UUID,
    directory: Path | None = None,
) -> SharePreview:
    """Build a share preview with credential warnings and a content-bound approval digest."""
    binding = _require_remote_binding(store, directory)
    note = store.get_private_note(binding, note_id)
    payload = note.payload.normalized()
    findings = scan_memory_for_secrets(title=payload.title, body=payload.body)
    digest = compute_approval_digest(
        server_key=binding.server_key,
        account_username=binding.account_username,
        project_id=binding.project_id,
        generation=binding.generation,
        base_rev=note.base_rev,
        note_id=note.note_id,
        payload=payload,
    )
    return SharePreview(
        server_key=binding.server_key,
        account_username=binding.account_username,
        project_id=binding.project_id,
        project_slug=binding.project_slug,
        project_name=binding.project_name,
        audience=AUDIENCE_PROJECT_MEMBERS,
        generation=binding.generation,
        base_rev=note.base_rev,
        note_id=note.note_id,
        payload=payload,
        secret_findings=findings,
        approval_digest=digest,
    )


def publish_approved_share(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    *,
    note_id: UUID,
    confirmed_digest: str,
    directory: Path | None = None,
    allow_secret_warning: bool = False,
) -> PublishShareResult:
    """Publish an immutable approved snapshot copy and persist receipt WITHOUT moving `applied`."""
    binding = _require_remote_binding(store, directory)
    preview = prepare_share(store, note_id=note_id, directory=directory)
    if confirmed_digest.strip().lower() != preview.approval_digest:
        raise ValidationDomainError(
            "invalid_approval_digest",
            "Código de confirmação inválido ou desatualizado. "
            "Gere uma nova prévia com `mem share <id> --preview`.",
        )
    if preview.secret_findings and not allow_secret_warning:
        raise ValidationDomainError(
            "secret_detected",
            "Possível credencial detectada no texto. Remova o dado sensível antes de "
            "compartilhar (ou use --allow-secret-warning se for um exemplo fictício).",
        )

    outbox = store.get_or_create_approved_outbox(
        binding,
        source_note_id=preview.note_id,
        base_rev=preview.base_rev,
        payload=preview.payload,
        approval_digest=preview.approval_digest,
    )
    request_body = {
        "operation_id": str(outbox.operation_id),
        "generation": outbox.generation,
        "base_rev": outbox.base_rev,
        "kind": outbox.kind.value,
        "memory_id": str(outbox.memory_id),
        "expected_version": None,
        "payload": outbox.payload.to_canonical_dict(),
    }
    receipt = api_client.submit_operation(binding.project_id, request_body)
    store.record_publication_receipt(binding, operation_id=outbox.operation_id, receipt=receipt)

    cursor = store.get_or_init_cursor(binding)
    event_rev = int(receipt["event_rev"])
    head_at_commit = int(receipt["head_at_commit"])
    previous_head = int(receipt["previous_head"])
    behind_at_submit = bool(receipt["behind_at_submit"])
    sync_required = bool(receipt["sync_required"])
    pending_count = max(head_at_commit - cursor.applied_rev, 0)
    message = (
        f"{outbox.payload.title} foi publicado na revisão {event_rev}. "
        f"Sua cópia está na {cursor.applied_rev}. "
        f"Há {pending_count} mudança(s) para sincronizar. "
        "Seu trabalho está salvo."
    )
    return PublishShareResult(
        operation_id=outbox.operation_id,
        memory_id=outbox.memory_id,
        source_note_id=preview.note_id,
        event_rev=event_rev,
        head_at_commit=head_at_commit,
        previous_head=previous_head,
        applied_rev=cursor.applied_rev,
        behind_at_submit=behind_at_submit,
        sync_required=sync_required,
        pending_count=pending_count,
        message=message,
    )


def _parse_event_dict(raw: dict[str, Any]) -> SharedEventRecord:
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise ValidationDomainError("invalid_event", "Evento recebido sem campo payload válido.")
    raw_components = payload.get("components", [])
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    return SharedEventRecord(
        rev=int(raw["rev"]),
        generation=int(raw["generation"]),
        operation_id=UUID(str(raw["operation_id"])),
        kind=str(raw["kind"]),
        actor_id=UUID(str(raw["actor_id"])),
        actor_username=str(raw["actor_username"]),
        memory_id=UUID(str(raw["memory_id"])),
        item_version=int(raw["item_version"]),
        base_rev=int(raw["base_rev"]),
        memory_type=str(payload["type"]),
        title=str(payload["title"]) if payload.get("title") is not None else None,
        body=str(payload["body"]) if payload.get("body") is not None else None,
        components=components,
        task=str(payload["task"]) if payload.get("task") is not None else None,
        branch=str(payload["branch"]) if payload.get("branch") is not None else None,
        commit=str(payload["commit"]) if payload.get("commit") is not None else None,
        purged_at=str(raw["purged_at"]) if raw.get("purged_at") is not None else None,
        created_at=str(raw["created_at"]),
    )


def pull_cycle(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    *,
    directory: Path | None = None,
    page_limit: int = 100,
    on_before_recheck: Callable[[], None] | None = None,
) -> PullCycleResult:
    """Execute one bounded pull cycle over `(applied_rev, head_rev]`."""
    if page_limit < 1 or page_limit > 500:
        raise ValidationDomainError("invalid_limit", "page_limit deve estar entre 1 e 500.")
    binding = _require_remote_binding(store, directory)
    cursor = store.get_or_init_cursor(binding)
    status = api_client.get_project_status(binding.project_id)
    if UUID(str(status["project_id"])) != binding.project_id:
        raise ConflictError("project_mismatch", "Resposta de status de projeto divergente.")
    server_gen = int(status["generation"])
    if server_gen != cursor.generation:
        raise ConflictError(
            "generation_mismatch",
            f"A geração do projeto mudou no servidor ({cursor.generation} -> {server_gen}).",
        )

    cycle_until = int(status["head_rev"])
    store.update_last_known_head(binding, cycle_until)
    applied_before = cursor.applied_rev
    working_applied = applied_before
    pages_fetched = 0
    applied_events: list[SharedEventRecord] = []

    while working_applied < cycle_until:
        page = api_client.list_project_events(
            binding.project_id,
            generation=binding.generation,
            after=working_applied,
            until=cycle_until,
            limit=page_limit,
        )
        pages_fetched += 1
        if UUID(str(page["project_id"])) != binding.project_id:
            raise ConflictError("project_mismatch", "Página de eventos de projeto divergente.")
        if int(page["generation"]) != binding.generation:
            raise ConflictError("generation_mismatch", "Página de eventos de geração divergente.")
        raw_events = page.get("events", [])
        if not isinstance(raw_events, list):
            raise ValidationDomainError("invalid_event_page", "Campo events inválido na resposta.")

        parsed_events = [_parse_event_dict(item) for item in raw_events]
        new_applied, newly_added = store.apply_event_page(binding, parsed_events)
        applied_events.extend(newly_added)
        if new_applied <= working_applied:
            raise ConflictError(
                "incomplete_event_stream",
                f"Servidor não retornou novos eventos após a revisão {working_applied} "
                f"(limite {cycle_until}).",
            )
        working_applied = new_applied
        has_more = bool(page.get("has_more", False))
        if not has_more and working_applied < cycle_until:
            raise ConflictError(
                "incomplete_event_stream",
                f"Fluxo de eventos encerrado prematuramente em {working_applied} "
                f"(limite {cycle_until}).",
            )

    if on_before_recheck is not None:
        on_before_recheck()

    after_status = api_client.get_project_status(binding.project_id)
    if int(after_status["generation"]) != binding.generation:
        raise ConflictError(
            "generation_mismatch",
            "A geração do projeto mudou durante a sincronização.",
        )
    server_head_after = int(after_status["head_rev"])
    store.update_last_known_head(binding, server_head_after)
    return PullCycleResult(
        applied_before=applied_before,
        applied_after=working_applied,
        cycle_until=cycle_until,
        server_head_after=server_head_after,
        events_applied=len(applied_events),
        pages_fetched=pages_fetched,
        cycles_executed=1,
        more_available=server_head_after > working_applied,
        applied_events=tuple(applied_events),
    )


def pull_until_caught_up(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    *,
    directory: Path | None = None,
    page_limit: int = 100,
    max_cycles: int = 10,
    on_first_cycle_before_recheck: Callable[[], None] | None = None,
) -> PullCycleResult:
    """Repeat bounded pull cycles until the local copy catches up with `server_head`."""
    total_applied: list[SharedEventRecord] = []
    total_pages = 0
    cycles = 0
    applied_start = 0
    last_result: PullCycleResult | None = None

    while cycles < max_cycles:
        hook = on_first_cycle_before_recheck if cycles == 0 else None
        result = pull_cycle(
            store,
            api_client,
            directory=directory,
            page_limit=page_limit,
            on_before_recheck=hook,
        )
        if cycles == 0:
            applied_start = result.applied_before
        total_applied.extend(result.applied_events)
        total_pages += result.pages_fetched
        cycles += 1
        last_result = result
        if not result.more_available:
            break

    if last_result is None:
        raise ValidationDomainError(
            "invalid_max_cycles",
            "max_cycles deve ser maior ou igual a 1.",
        )
    return PullCycleResult(
        applied_before=applied_start,
        applied_after=last_result.applied_after,
        cycle_until=last_result.cycle_until,
        server_head_after=last_result.server_head_after,
        events_applied=len(total_applied),
        pages_fetched=total_pages,
        cycles_executed=cycles,
        more_available=last_result.more_available,
        applied_events=tuple(total_applied),
    )


def build_review_summary(
    store: LocalMemoryStore,
    *,
    directory: Path | None = None,
    session_id: str | None = None,
) -> ReviewSummary:
    """Build an ordered human-review summary of unreviewed applied events for this session."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    reviewed_rev = store.get_session_reviewed_rev(binding, resolved_session)
    after_rev = reviewed_rev if reviewed_rev is not None else 0
    events = tuple(store.list_shared_events(binding, after_rev=after_rev))

    if not events:
        if cursor.applied_rev == 0:
            message = "Nenhuma mudança compartilhada pendente de revisão nesta sessão."
        else:
            message = (
                f"Sessão '{resolved_session}' está revisada até a revisão {cursor.applied_rev}."
            )
        return ReviewSummary(
            session_id=resolved_session,
            project_slug=binding.project_slug,
            applied_rev=cursor.applied_rev,
            reviewed_rev=reviewed_rev,
            events=(),
            concurrent_detected=False,
            message=message,
        )

    own_events = [ev for ev in events if ev.actor_username == binding.account_username]
    peer_events = [ev for ev in events if ev.actor_username != binding.account_username]
    concurrent_detected = bool(
        own_events and peer_events and any(ev.base_rev < ev.rev - 1 for ev in events)
    )

    lines: list[str] = []
    for ev in peer_events:
        label = ev.title or "(item removido)"
        lines.append(f"{ev.actor_username} publicou '{label}' (rev {ev.rev}).")
    for ev in own_events:
        label = ev.title or "(item removido)"
        lines.append(f"Você publicou '{label}' (rev {ev.rev}).")
    if concurrent_detected:
        lines.append(
            "A compatibilidade entre as contribuições concorrentes ainda precisa ser verificada."
        )
    lines.append(
        f"Revise as mudanças até a revisão {cursor.applied_rev} e confirme para continuar."
    )
    return ReviewSummary(
        session_id=resolved_session,
        project_slug=binding.project_slug,
        applied_rev=cursor.applied_rev,
        reviewed_rev=reviewed_rev,
        events=events,
        concurrent_detected=concurrent_detected,
        message=" ".join(lines),
    )


def confirm_review(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None = None,
    *,
    confirmed_rev: int,
    directory: Path | None = None,
    session_id: str | None = None,
) -> ReviewConfirmationResult:
    """Confirm human review for `session_id` and recheck live server head if remote."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    if confirmed_rev != cursor.applied_rev:
        raise ValidationDomainError(
            "review_revision_mismatch",
            f"A revisão confirmada ({confirmed_rev}) não corresponde à cópia aplicada "
            f"({cursor.applied_rev}). Sincronize antes de confirmar.",
        )

    store.set_session_reviewed_rev(binding, resolved_session, confirmed_rev)
    if binding.mode is BindingMode.LOCAL:
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=None,
            edit_ready=True,
            reason="Projeto local individual pronto para edição.",
        )

    if api_client is None:
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=None,
            edit_ready=False,
            reason="Sem verificação do servidor remoto; edição não liberada no modo estrito.",
        )

    status = api_client.get_project_status(binding.project_id)
    server_head = int(status["head_rev"])
    server_gen = int(status["generation"])
    server_state = str(status["state"])
    server_role = Role(str(status["role"]))
    store.update_last_known_head(binding, server_head)

    if server_gen != cursor.generation:
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=server_head,
            edit_ready=False,
            reason="A geração do projeto mudou no servidor.",
        )
    if server_state != "active":
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=server_head,
            edit_ready=False,
            reason=f"Projeto não está ativo (estado: {server_state}).",
        )
    if not server_role.can_write():
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=server_head,
            edit_ready=False,
            reason=f"Papel '{server_role.value}' não possui permissão de escrita.",
        )
    if server_head > confirmed_rev:
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=server_head,
            edit_ready=False,
            reason=(
                f"Novas mudanças chegaram no servidor (head={server_head}). "
                f"Confirmar {confirmed_rev} não libera edição."
            ),
        )
    return ReviewConfirmationResult(
        session_id=resolved_session,
        reviewed_rev=confirmed_rev,
        applied_rev=cursor.applied_rev,
        server_head=server_head,
        edit_ready=True,
        reason=f"Revisão {confirmed_rev} confirmada e alinhada ao servidor. Edição liberada.",
    )


def get_status_snapshot(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None = None,
    *,
    directory: Path | None = None,
    session_id: str | None = None,
) -> StatusSnapshot:
    """Gather local SQLite state and live remote head (when available)."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    reviewed_rev = store.get_session_reviewed_rev(binding, resolved_session)
    private_count = len(store.list_private_notes(binding))
    shared_count = len(store.list_shared_memories(binding))
    outbox = store.list_outbox(binding)
    pending_approved = sum(1 for item in outbox if item.state is OutboxState.APPROVED)
    pending_sync = sum(1 for item in outbox if item.state is OutboxState.PUBLISHED_PENDING_SYNC)

    server_head: int | None = None
    server_state: str | None = None
    server_role: str | None = None
    offline_error: str | None = None

    if binding.mode is BindingMode.LOCAL:
        edit_ready = True
        status_label = "modo local individual (offline)"
    else:
        if api_client is not None:
            try:
                status = api_client.get_project_status(binding.project_id)
                server_head = int(status["head_rev"])
                server_state = str(status["state"])
                server_role = str(status["role"])
                store.update_last_known_head(binding, server_head)
                cursor = store.get_or_init_cursor(binding)
            except Exception as exc:
                offline_error = str(exc)

        can_write = server_role is not None and Role(server_role).can_write()
        edit_ready = bool(
            server_head is not None
            and server_state == "active"
            and can_write
            and reviewed_rev is not None
            and reviewed_rev == cursor.applied_rev == server_head
        )
        if pending_sync > 0:
            status_label = "publicado, aguardando atualização"
        elif offline_error is not None:
            status_label = "offline (servidor indisponível)"
        elif server_head is not None and cursor.applied_rev < server_head:
            status_label = "desatualizado (execute `mem sync`)"
        elif reviewed_rev is None or reviewed_rev < cursor.applied_rev:
            status_label = "aguardando revisão da sessão"
        elif edit_ready:
            status_label = "sincronizado e revisado"
        else:
            status_label = "somente leitura ou aguardando confirmação"

    return StatusSnapshot(
        binding=binding,
        session_id=resolved_session,
        applied_rev=cursor.applied_rev,
        reviewed_rev=reviewed_rev,
        last_known_head=cursor.last_known_head,
        server_head=server_head,
        server_state=server_state,
        server_role=server_role,
        private_notes_count=private_count,
        shared_memories_count=shared_count,
        pending_approved_count=pending_approved,
        pending_sync_count=pending_sync,
        offline_error=offline_error,
        edit_ready=edit_ready,
        status_label=status_label,
    )
