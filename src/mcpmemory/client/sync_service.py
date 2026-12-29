"""Client-side application services for solo mode, sharing, conflict resolution and sync."""

import difflib
import hashlib
import json
import re
from collections.abc import Callable, Sequence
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
    PrivateNoteRecord,
    SharedEventRecord,
    SharedMemoryRecord,
    normalize_workspace_dir,
    resolve_session_id,
)
from mcpmemory.domain.errors import (
    ConflictError,
    DomainError,
    NotFoundError,
    ValidationDomainError,
)
from mcpmemory.domain.models import Role, validate_slug
from mcpmemory.domain.operations import MemoryPayload, MemoryState, OperationKind
from mcpmemory.graph.models import RelationPayload

AUDIENCE_PROJECT_MEMBERS = "membros autorizados do projeto"
_SLUG_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")
QUARANTINE_CONFLICT_CODES = frozenset(
    {
        "version_conflict",
        "stale_base",
        "key_conflict",
        "item_exists",
        "item_deleted",
        "generation_mismatch",
        "project_not_active",
    }
)


@dataclass(frozen=True)
class SharePreview:
    """Preview displayed to a human before publishing an immutable approved create/update copy."""

    server_key: str
    account_username: str
    project_id: UUID
    project_slug: str
    project_name: str
    audience: str
    generation: int
    base_rev: int
    kind: OperationKind
    note_id: UUID
    target_memory_id: UUID | None
    expected_version: int | None
    payload: MemoryPayload
    secret_findings: tuple[SecretFinding, ...]
    approval_digest: str


@dataclass(frozen=True)
class DeletePreview:
    """Preview displayed before publishing a conditional tombstone deletion."""

    server_key: str
    account_username: str
    project_id: UUID
    project_slug: str
    project_name: str
    audience: str
    generation: int
    base_rev: int
    memory_id: UUID
    expected_version: int
    current_title: str | None
    approval_digest: str


@dataclass(frozen=True)
class PublishShareResult:
    """Outcome of publishing an approved snapshot (without advancing `applied_rev`)."""

    operation_id: UUID
    memory_id: UUID
    source_note_id: UUID | None
    kind: OperationKind
    event_rev: int
    item_version: int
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
class MemoryDiffResult:
    """Comparison view across base version, local draft and remote state (or two versions)."""

    mode: str
    conflict_status: str
    memory_id: UUID | None
    note_id: UUID | None
    base_label: str | None
    left_label: str
    right_label: str
    base_text: str | None
    left_text: str
    right_text: str
    unified_diff: str
    guidance: str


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
    quarantined_count: int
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
    kind: OperationKind = OperationKind.CREATE,
    note_id: UUID | None = None,
    memory_id: UUID | None = None,
    expected_version: int | None = None,
    payload: MemoryPayload | None = None,
) -> str:
    """Compute a deterministic 16-char approval code bound to destination, target and content."""
    canonical = {
        "account_username": account_username,
        "base_rev": base_rev,
        "expected_version": expected_version,
        "generation": generation,
        "kind": kind.value,
        "memory_id": str(memory_id) if memory_id is not None else None,
        "note_id": str(note_id) if note_id is not None else None,
        "payload": payload.to_canonical_dict() if payload is not None else None,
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
    """Build a share preview (create or update) with credential warnings and approval digest."""
    binding = _require_remote_binding(store, directory)
    note = store.get_private_note(binding, note_id)
    payload = note.payload.normalized()
    kind = OperationKind.UPDATE if note.target_memory_id is not None else OperationKind.CREATE
    findings = scan_memory_for_secrets(title=payload.title, body=payload.body)
    digest = compute_approval_digest(
        server_key=binding.server_key,
        account_username=binding.account_username,
        project_id=binding.project_id,
        generation=binding.generation,
        base_rev=note.base_rev,
        kind=kind,
        note_id=note.note_id,
        memory_id=note.target_memory_id,
        expected_version=note.expected_version,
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
        kind=kind,
        note_id=note.note_id,
        target_memory_id=note.target_memory_id,
        expected_version=note.expected_version,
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
    """Publish an approved create/update snapshot WITHOUT advancing `applied_rev`."""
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
        kind=preview.kind,
        memory_id=preview.target_memory_id,
        expected_version=preview.expected_version,
    )
    request_body: dict[str, Any] = {
        "operation_id": str(outbox.operation_id),
        "generation": outbox.generation,
        "base_rev": outbox.base_rev,
        "kind": outbox.kind.value,
        "memory_id": str(outbox.memory_id),
        "expected_version": outbox.expected_version,
        "payload": outbox.payload.to_canonical_dict() if outbox.payload is not None else None,
    }
    try:
        receipt = api_client.submit_operation(binding.project_id, request_body)
    except ConflictError as exc:
        if exc.code in QUARANTINE_CONFLICT_CODES:
            store.mark_outbox_quarantined(
                binding,
                operation_id=outbox.operation_id,
                conflict_code=exc.code,
                conflict_message=exc.message,
            )
        raise

    store.record_publication_receipt(binding, operation_id=outbox.operation_id, receipt=receipt)
    cursor = store.get_or_init_cursor(binding)
    event_rev = int(receipt["event_rev"])
    item_version = int(receipt["item_version"])
    head_at_commit = int(receipt["head_at_commit"])
    previous_head = int(receipt["previous_head"])
    behind_at_submit = bool(receipt["behind_at_submit"])
    sync_required = bool(receipt["sync_required"])
    pending_count = max(head_at_commit - cursor.applied_rev, 0)
    action_label = "atualizado" if outbox.kind is OperationKind.UPDATE else "publicado"
    message = (
        f"{preview.payload.title} foi {action_label} na revisão {event_rev} "
        f"(v{item_version}). Sua cópia está na {cursor.applied_rev}. "
        f"Há {pending_count} mudança(s) para sincronizar. "
        "Seu trabalho está salvo."
    )
    return PublishShareResult(
        operation_id=outbox.operation_id,
        memory_id=outbox.memory_id,
        source_note_id=preview.note_id,
        kind=outbox.kind,
        event_rev=event_rev,
        item_version=item_version,
        head_at_commit=head_at_commit,
        previous_head=previous_head,
        applied_rev=cursor.applied_rev,
        behind_at_submit=behind_at_submit,
        sync_required=sync_required,
        pending_count=pending_count,
        message=message,
    )


def prepare_delete(
    store: LocalMemoryStore,
    *,
    memory_id: UUID,
    directory: Path | None = None,
) -> DeletePreview:
    """Build a deletion preview bound to the current applied revision and memory version."""
    binding = _require_remote_binding(store, directory)
    shared = store.get_shared_memory(binding, memory_id)
    if shared is None:
        raise NotFoundError(
            "memory_not_found",
            f"Memória compartilhada não encontrada na cópia local: {memory_id}.",
        )
    if shared.state is MemoryState.DELETED:
        raise ConflictError(
            "item_deleted",
            "Esta memória já foi removida neste projeto.",
        )
    cursor = store.get_or_init_cursor(binding)
    digest = compute_approval_digest(
        server_key=binding.server_key,
        account_username=binding.account_username,
        project_id=binding.project_id,
        generation=binding.generation,
        base_rev=cursor.applied_rev,
        kind=OperationKind.DELETE,
        memory_id=shared.memory_id,
        expected_version=shared.current_version,
        payload=None,
    )
    return DeletePreview(
        server_key=binding.server_key,
        account_username=binding.account_username,
        project_id=binding.project_id,
        project_slug=binding.project_slug,
        project_name=binding.project_name,
        audience=AUDIENCE_PROJECT_MEMBERS,
        generation=binding.generation,
        base_rev=cursor.applied_rev,
        memory_id=shared.memory_id,
        expected_version=shared.current_version,
        current_title=shared.title,
        approval_digest=digest,
    )


def publish_approved_delete(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    *,
    memory_id: UUID,
    confirmed_digest: str,
    directory: Path | None = None,
) -> PublishShareResult:
    """Submit a conditional tombstone DELETE operation without advancing `applied_rev`."""
    binding = _require_remote_binding(store, directory)
    preview = prepare_delete(store, memory_id=memory_id, directory=directory)
    if confirmed_digest.strip().lower() != preview.approval_digest:
        raise ValidationDomainError(
            "invalid_approval_digest",
            "Código de confirmação inválido ou desatualizado. "
            "Gere uma nova prévia com `mem delete <id> --preview`.",
        )

    outbox = store.get_or_create_approved_outbox(
        binding,
        source_note_id=None,
        base_rev=preview.base_rev,
        payload=None,
        approval_digest=preview.approval_digest,
        kind=OperationKind.DELETE,
        memory_id=preview.memory_id,
        expected_version=preview.expected_version,
    )
    request_body = {
        "operation_id": str(outbox.operation_id),
        "generation": outbox.generation,
        "base_rev": outbox.base_rev,
        "kind": OperationKind.DELETE.value,
        "memory_id": str(outbox.memory_id),
        "expected_version": outbox.expected_version,
        "payload": None,
    }
    try:
        receipt = api_client.submit_operation(binding.project_id, request_body)
    except ConflictError as exc:
        if exc.code in QUARANTINE_CONFLICT_CODES:
            store.mark_outbox_quarantined(
                binding,
                operation_id=outbox.operation_id,
                conflict_code=exc.code,
                conflict_message=exc.message,
            )
        raise

    store.record_publication_receipt(binding, operation_id=outbox.operation_id, receipt=receipt)
    cursor = store.get_or_init_cursor(binding)
    event_rev = int(receipt["event_rev"])
    item_version = int(receipt["item_version"])
    head_at_commit = int(receipt["head_at_commit"])
    previous_head = int(receipt["previous_head"])
    pending_count = max(head_at_commit - cursor.applied_rev, 0)
    label = preview.current_title or str(preview.memory_id)
    message = (
        f"Remoção de '{label}' registrada na revisão {event_rev} "
        f"(tombstone v{item_version}). Sua cópia está na {cursor.applied_rev}. "
        f"Há {pending_count} mudança(s) para sincronizar."
    )
    return PublishShareResult(
        operation_id=outbox.operation_id,
        memory_id=outbox.memory_id,
        source_note_id=None,
        kind=OperationKind.DELETE,
        event_rev=event_rev,
        item_version=item_version,
        head_at_commit=head_at_commit,
        previous_head=previous_head,
        applied_rev=cursor.applied_rev,
        behind_at_submit=False,
        sync_required=True,
        pending_count=pending_count,
        message=message,
    )


def _format_memory_text(
    *,
    title: str | None,
    body: str | None,
    components: Sequence[str],
    task: str | None,
    exclusive_key: str | None,
    source_refs: Sequence[str],
    purged: bool = False,
) -> str:
    if purged:
        return "(conteúdo expurgado)\n"
    lines = [
        f"title: {title or ''}",
        f"components: {', '.join(components)}",
    ]
    if task:
        lines.append(f"task: {task}")
    if exclusive_key:
        lines.append(f"exclusive_key: {exclusive_key}")
    if source_refs:
        lines.append(f"source_refs: {', '.join(source_refs)}")
    lines.append("")
    lines.append(body or "")
    return "\n".join(lines) + "\n"


def _build_unified_diff(
    left_label: str,
    left_text: str,
    right_label: str,
    right_text: str,
) -> str:
    return "".join(
        difflib.unified_diff(
            left_text.splitlines(keepends=True),
            right_text.splitlines(keepends=True),
            fromfile=left_label,
            tofile=right_label,
        )
    )


def compute_draft_diff(
    store: LocalMemoryStore,
    *,
    note_id: UUID,
    directory: Path | None = None,
) -> MemoryDiffResult:
    """Compare a local draft against its base version and current remote projection."""
    binding = store.resolve_binding(directory)
    note = store.get_private_note(binding, note_id)
    cursor = store.get_or_init_cursor(binding)
    local_text = _format_memory_text(
        title=note.payload.title,
        body=note.payload.body,
        components=note.payload.components,
        task=note.payload.task,
        exclusive_key=note.payload.exclusive_key,
        source_refs=note.payload.source_refs,
    )

    remote: SharedMemoryRecord | None = None
    conflict_status = "ok"
    if note.target_memory_id is not None:
        remote = store.get_shared_memory(binding, note.target_memory_id)
        if remote is None:
            conflict_status = "missing_remote"
        elif remote.state is MemoryState.DELETED:
            conflict_status = "item_deleted"
        elif note.expected_version is not None and remote.current_version != note.expected_version:
            conflict_status = "version_conflict"
        elif note.base_rev < cursor.applied_rev:
            conflict_status = "stale_base"
    elif note.payload.exclusive_key is not None:
        occupant = store.find_active_memory_by_exclusive_key(binding, note.payload.exclusive_key)
        if occupant is not None:
            remote = occupant
            conflict_status = "key_conflict"

    if remote is None:
        return MemoryDiffResult(
            mode="draft",
            conflict_status=conflict_status,
            memory_id=note.target_memory_id,
            note_id=note.note_id,
            base_label=f"base@{note.base_rev}",
            left_label=f"rascunho:{note.note_id}",
            right_label="remoto:(inexistente)",
            base_text=None,
            left_text=local_text,
            right_text="",
            unified_diff="",
            guidance="Sem memória remota correspondente; pronta para publicação aditiva."
            if conflict_status == "ok"
            else "A memória alvo não está presente na cópia local. Execute `mem sync`.",
        )

    base_label: str | None = None
    base_text: str | None = None
    if note.expected_version is not None:
        for ev in store.list_memory_events(binding, remote.memory_id):
            if ev.item_version == note.expected_version:
                base_label = f"base:{remote.memory_id}@v{ev.item_version} ({ev.actor_username})"
                base_text = _format_memory_text(
                    title=ev.title,
                    body=ev.body,
                    components=ev.components,
                    task=ev.task,
                    exclusive_key=ev.exclusive_key,
                    source_refs=ev.source_refs,
                    purged=ev.purged_at is not None,
                )
                break

    right_label = f"remoto:{remote.memory_id}@v{remote.current_version} ({remote.author_username})"
    right_text = _format_memory_text(
        title=remote.title,
        body=remote.body,
        components=remote.components,
        task=remote.task,
        exclusive_key=remote.exclusive_key,
        source_refs=remote.source_refs,
        purged=remote.state is MemoryState.DELETED,
    )
    diff_text = _build_unified_diff(right_label, right_text, f"rascunho:{note.note_id}", local_text)

    if conflict_status == "version_conflict":
        guidance = (
            f"Conflito de versão: esperado v{note.expected_version}, vigente "
            f"v{remote.current_version} ({remote.author_username}). "
            "Use `mem resolve` para atualizar a base/versão ou `--detach` para relato separado."
        )
    elif conflict_status == "key_conflict":
        guidance = (
            f"Chave exclusiva '{note.payload.exclusive_key}' ocupada por {remote.memory_id} "
            f"(v{remote.current_version}, {remote.author_username}). "
            "Use `mem resolve` para propor revisão ou `--detach` para relato sem chave exclusiva."
        )
    elif conflict_status == "stale_base":
        guidance = (
            f"Base antiga (rascunho em rev {note.base_rev}, cópia aplicada em "
            f"rev {cursor.applied_rev}). Use `mem resolve` para atualizar a base."
        )
    elif conflict_status == "item_deleted":
        guidance = (
            "O item remoto foi removido (tombstone). Use `mem resolve --detach` para "
            "preservar o rascunho como um novo relato independente."
        )
    else:
        guidance = "Rascunho alinhado à base e versão vigentes."

    return MemoryDiffResult(
        mode="draft",
        conflict_status=conflict_status,
        memory_id=remote.memory_id,
        note_id=note.note_id,
        base_label=base_label,
        left_label=f"rascunho:{note.note_id}",
        right_label=right_label,
        base_text=base_text,
        left_text=local_text,
        right_text=right_text,
        unified_diff=diff_text,
        guidance=guidance,
    )


def compute_version_diff(
    store: LocalMemoryStore,
    *,
    memory_id: UUID,
    from_version: int | None = None,
    to_version: int | None = None,
    directory: Path | None = None,
) -> MemoryDiffResult:
    """Compare two stored versions of a shared memory in local SQLite."""
    binding = store.resolve_binding(directory)
    events = store.list_memory_events(binding, memory_id)
    if not events:
        raise NotFoundError(
            "memory_not_found",
            f"Nenhuma versão local encontrada para a memória {memory_id}.",
        )
    by_version = {ev.item_version: ev for ev in events}
    versions = sorted(by_version.keys())
    resolved_to = to_version if to_version is not None else versions[-1]
    if from_version is not None:
        resolved_from = from_version
    elif len(versions) >= 2:
        resolved_from = versions[-2]
    else:
        resolved_from = versions[0]

    if resolved_from not in by_version or resolved_to not in by_version:
        raise NotFoundError(
            "version_not_found",
            f"Versão solicitada indisponível (disponíveis: {versions}).",
        )
    left_ev = by_version[resolved_from]
    right_ev = by_version[resolved_to]
    left_label = (
        f"{memory_id}@v{left_ev.item_version} (rev {left_ev.rev}, {left_ev.actor_username})"
    )
    right_label = (
        f"{memory_id}@v{right_ev.item_version} (rev {right_ev.rev}, {right_ev.actor_username})"
    )
    left_text = _format_memory_text(
        title=left_ev.title,
        body=left_ev.body,
        components=left_ev.components,
        task=left_ev.task,
        exclusive_key=left_ev.exclusive_key,
        source_refs=left_ev.source_refs,
        purged=left_ev.purged_at is not None,
    )
    right_text = _format_memory_text(
        title=right_ev.title,
        body=right_ev.body,
        components=right_ev.components,
        task=right_ev.task,
        exclusive_key=right_ev.exclusive_key,
        source_refs=right_ev.source_refs,
        purged=right_ev.purged_at is not None,
    )
    diff_text = _build_unified_diff(left_label, left_text, right_label, right_text)
    return MemoryDiffResult(
        mode="version",
        conflict_status="purged" if right_ev.purged_at is not None else "ok",
        memory_id=memory_id,
        note_id=None,
        base_label=None,
        left_label=left_label,
        right_label=right_label,
        base_text=None,
        left_text=left_text,
        right_text=right_text,
        unified_diff=diff_text,
        guidance="Item removido (conteúdo expurgado)."
        if right_ev.purged_at is not None
        else f"Comparando v{left_ev.item_version} -> v{right_ev.item_version}.",
    )


def resolve_conflict_draft(
    store: LocalMemoryStore,
    *,
    note_id: UUID,
    directory: Path | None = None,
    title: str | None = None,
    body: str | None = None,
    components: Sequence[str] | None = None,
    task: str | None = None,
    source_refs: Sequence[str] | None = None,
    detach_as_new: bool = False,
) -> PrivateNoteRecord:
    """Re-anchor a conflicted draft onto current `applied_rev` and updated version/sources."""
    binding = store.resolve_binding(directory)
    note = store.get_private_note(binding, note_id)
    cursor = store.get_or_init_cursor(binding)
    merged_refs: list[str] = list(note.payload.source_refs)
    if source_refs:
        merged_refs.extend(source_refs)

    if detach_as_new:
        return store.update_private_note(
            binding,
            note_id,
            title=title,
            body=body,
            components=components,
            task=task,
            exclusive_key=None,
            source_refs=merged_refs,
            base_rev=cursor.applied_rev,
            clear_target=True,
        )

    target_memory: SharedMemoryRecord | None = None
    if note.target_memory_id is not None:
        target_memory = store.get_shared_memory(binding, note.target_memory_id)
    elif note.payload.exclusive_key is not None:
        target_memory = store.find_active_memory_by_exclusive_key(
            binding,
            note.payload.exclusive_key,
        )

    if target_memory is None:
        raise NotFoundError(
            "memory_not_found",
            "Não há memória remota ativa para vincular na resolução. "
            "Sincronize primeiro ou use --detach para publicar como relato independente.",
        )
    if target_memory.state is MemoryState.DELETED:
        raise ConflictError(
            "item_deleted",
            "A memória alvo foi removida. Use --detach para publicar um novo relato independente.",
        )

    provenance_ref = f"memory:{target_memory.memory_id}@v{target_memory.current_version}"
    if provenance_ref not in merged_refs:
        merged_refs.append(provenance_ref)

    return store.update_private_note(
        binding,
        note_id,
        title=title,
        body=body,
        components=components,
        task=task,
        source_refs=merged_refs,
        base_rev=cursor.applied_rev,
        target_memory_id=target_memory.memory_id,
        expected_version=target_memory.current_version,
    )


def _parse_event_dict(raw: dict[str, Any]) -> SharedEventRecord:
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise ValidationDomainError("invalid_event", "Evento recebido sem campo payload válido.")
    raw_components = payload.get("components", [])
    components = (
        tuple(str(item) for item in raw_components) if isinstance(raw_components, list) else ()
    )
    raw_refs = payload.get("source_refs", [])
    source_refs = tuple(str(item) for item in raw_refs) if isinstance(raw_refs, list) else ()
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
        exclusive_key=str(payload["exclusive_key"])
        if payload.get("exclusive_key") is not None
        else None,
        source_refs=source_refs,
        relation=(
            RelationPayload.from_dict(payload["relation"])
            if isinstance(payload.get("relation"), dict)
            else None
        ),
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
    try:
        status = api_client.get_project_status(binding.project_id)
    except DomainError as exc:
        if exc.code in {"project_not_found", "forbidden"}:
            store.invalidate_revoked_mirror(binding)
        raise
    if UUID(str(status["project_id"])) != binding.project_id:
        raise ConflictError("project_mismatch", "Resposta de status de projeto divergente.")
    server_gen = int(status["generation"])
    if server_gen != cursor.generation:
        store.invalidate_revoked_mirror(binding)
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
        try:
            page = api_client.list_project_events(
                binding.project_id,
                generation=binding.generation,
                after=working_applied,
                until=cycle_until,
                limit=page_limit,
            )
        except DomainError as exc:
            if exc.code in {"project_not_found", "forbidden", "generation_mismatch"}:
                store.invalidate_revoked_mirror(binding)
            raise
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


def bootstrap_from_snapshot(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    *,
    directory: Path | None = None,
    page_limit: int = 100,
) -> PullCycleResult:
    """Install a verified consistent snapshot at S and then pull any events in (S, head]."""
    binding = store.resolve_binding(directory)
    if binding.mode is not BindingMode.REMOTE:
        raise ValidationDomainError(
            "local_mode_only",
            "Fotografia consistente só está disponível para projetos remotos.",
        )
    snapshot = api_client.get_project_snapshot(binding.project_id)
    installed_rev = store.install_consistent_snapshot(binding, snapshot)
    follow_up = pull_until_caught_up(
        store,
        api_client,
        directory=directory,
        page_limit=page_limit,
    )
    return PullCycleResult(
        applied_before=installed_rev,
        applied_after=follow_up.applied_after,
        cycle_until=follow_up.cycle_until,
        server_head_after=follow_up.server_head_after,
        events_applied=follow_up.events_applied,
        pages_fetched=follow_up.pages_fetched,
        cycles_executed=follow_up.cycles_executed,
        more_available=follow_up.more_available,
        applied_events=follow_up.applied_events,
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
        if ev.kind == OperationKind.DELETE.value or ev.purged_at is not None:
            lines.append(f"{ev.actor_username} removeu um item (rev {ev.rev}).")
        else:
            label = ev.title or "(item removido)"
            lines.append(f"{ev.actor_username} publicou '{label}' (rev {ev.rev}).")
    for ev in own_events:
        if ev.kind == OperationKind.DELETE.value or ev.purged_at is not None:
            lines.append(f"Você removeu um item (rev {ev.rev}).")
        else:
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
    quarantined_count = len(store.list_outbox(binding, states=[OutboxState.QUARANTINED]))
    if quarantined_count > 0:
        return ReviewConfirmationResult(
            session_id=resolved_session,
            reviewed_rev=confirmed_rev,
            applied_rev=cursor.applied_rev,
            server_head=server_head,
            edit_ready=False,
            reason=(
                f"Há {quarantined_count} operação(ões) em quarentena. "
                "Resolva com `mem diff` / `mem resolve` antes de liberar edição."
            ),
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
    store.clear_offline_reconciliation(binding, resolved_session)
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
    shared_count = sum(
        1 for m in store.list_shared_memories(binding) if m.state is MemoryState.ACTIVE
    )
    outbox = store.list_outbox(binding)
    pending_approved = sum(1 for item in outbox if item.state is OutboxState.APPROVED)
    pending_sync = sum(1 for item in outbox if item.state is OutboxState.PUBLISHED_PENDING_SYNC)
    quarantined = sum(1 for item in outbox if item.state is OutboxState.QUARANTINED)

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
        elif quarantined > 0:
            status_label = "operação em quarentena (execute mem sync e mem diff)"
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
        quarantined_count=quarantined,
        offline_error=offline_error,
        edit_ready=edit_ready,
        status_label=status_label,
    )
