"""Stale-context guard (`mem check`), offline exception policy, `mem off` and `handoff`."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx

from mcpmemory.adapters.git_reader import (
    GitCommitVerification,
    GitWorkspaceSnapshot,
    inspect_git_workspace,
    verify_memory_commit,
)
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.store import (
    BindingMode,
    DirectoryBinding,
    LocalMemoryStore,
    OutboxState,
    PrivateNoteRecord,
    SessionStateRecord,
    resolve_session_id,
)
from mcpmemory.domain.errors import DomainError, PermissionDeniedError
from mcpmemory.domain.models import Role
from mcpmemory.domain.operations import MemoryPayload, MemoryState, MemoryType

PROTECTION_STRICT = "strict_enforced"
PROTECTION_ADVISORY = "advisory_only"


@dataclass(frozen=True)
class CheckResult:
    """Result returned by `mem check` before covered write operations."""

    allowed: bool
    code: str
    protection_level: str
    mode: str
    session_id: str
    device_id: str
    workspace_root: str
    project_slug: str
    project_id: UUID
    generation: int
    applied_rev: int
    reviewed_rev: int | None
    server_head: int | None
    quarantined_count: int
    offline_exception_active: bool
    offline_needs_reconciliation: bool
    optional_capture_paused: bool
    git_snapshot: GitWorkspaceSnapshot
    commit_warnings: tuple[GitCommitVerification, ...]
    pending_updates_summary: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class OptionalCaptureResult:
    """Outcome of toggling optional local capture/summaries (`mem off`)."""

    session_state: SessionStateRecord
    mode: str
    mandatory_sync_protection_active: bool
    message: str


def _collect_commit_warnings(
    store: LocalMemoryStore,
    binding: DirectoryBinding,
    workspace_path: Path,
) -> tuple[GitCommitVerification, ...]:
    seen_commits: set[str] = set()
    warnings: list[GitCommitVerification] = []
    for memory in store.list_shared_memories(binding):
        if memory.state is not MemoryState.ACTIVE or not memory.commit:
            continue
        sha = memory.commit.strip()
        if not sha or sha in seen_commits:
            continue
        seen_commits.add(sha)
        check = verify_memory_commit(workspace_path, sha)
        if check.status != "integrated":
            warnings.append(check)
    return tuple(warnings)


def _format_pending_updates(
    store: LocalMemoryStore,
    binding: DirectoryBinding,
    reviewed_rev: int | None,
) -> tuple[str, ...]:
    after_rev = reviewed_rev if reviewed_rev is not None else 0
    events = store.list_shared_events(binding, after_rev=after_rev)
    items: list[str] = []
    for ev in events:
        label = ev.title if ev.title is not None else "(item removido)"
        items.append(f"rev={ev.rev} ({ev.actor_username}): {label}")
    return tuple(items)


def _with_advisory_suffix(
    message: str,
    *,
    client_supports_hooks: bool,
) -> tuple[str, str]:
    if client_supports_hooks:
        return PROTECTION_STRICT, message
    return (
        PROTECTION_ADVISORY,
        f"{message} Limitação do cliente: somente aviso (hooks obrigatórios indisponíveis).",
    )


def check_write_access(
    store: LocalMemoryStore,
    api_client: MemoryApiClient | None = None,
    *,
    directory: Path | None = None,
    session_id: str | None = None,
    client_supports_hooks: bool = True,
) -> CheckResult:
    """Validate whether the current session may safely proceed with a covered edit."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    reviewed_rev = store.get_session_reviewed_rev(binding, resolved_session)
    session_state = store.get_session_state(binding, resolved_session)
    quarantined_count = len(store.list_outbox(binding, states=[OutboxState.QUARANTINED]))
    workspace_path = Path(binding.workspace_root)
    git_snapshot = inspect_git_workspace(workspace_path)
    commit_warnings = _collect_commit_warnings(store, binding, workspace_path)

    def _build(
        *,
        allowed: bool,
        code: str,
        server_head: int | None,
        pending: tuple[str, ...] = (),
        raw_message: str,
    ) -> CheckResult:
        protection_level, final_msg = _with_advisory_suffix(
            raw_message,
            client_supports_hooks=client_supports_hooks,
        )
        return CheckResult(
            allowed=allowed,
            code=code,
            protection_level=protection_level,
            mode=binding.mode.value,
            session_id=resolved_session,
            device_id=session_state.device_id,
            workspace_root=binding.workspace_root,
            project_slug=binding.project_slug,
            project_id=binding.project_id,
            generation=binding.generation,
            applied_rev=cursor.applied_rev,
            reviewed_rev=reviewed_rev,
            server_head=server_head,
            quarantined_count=quarantined_count,
            offline_exception_active=session_state.offline_override_enabled,
            offline_needs_reconciliation=session_state.offline_needs_reconciliation,
            optional_capture_paused=session_state.optional_capture_paused,
            git_snapshot=git_snapshot,
            commit_warnings=commit_warnings,
            pending_updates_summary=pending,
            message=final_msg,
        )

    if binding.mode is BindingMode.LOCAL:
        return _build(
            allowed=True,
            code="ok_local",
            server_head=None,
            raw_message="Modo local individual ativo. Edição liberada.",
        )

    # Mandatory checks below ALWAYS run for shared projects regardless of `mem off`.
    server_status: dict[str, object] | None = None
    if api_client is not None:
        try:
            server_status = api_client.get_project_status(binding.project_id)
        except (DomainError, httpx.HTTPError) as exc:
            if isinstance(exc, DomainError) and exc.code not in {"network_error"}:
                return _build(
                    allowed=False,
                    code=exc.code,
                    server_head=None,
                    raw_message=f"Verificação recusada pelo servidor: {exc.message}",
                )
            server_status = None

    if server_status is None:
        if session_state.offline_override_enabled:
            if not session_state.offline_needs_reconciliation:
                session_state = store.set_offline_exception(
                    binding,
                    resolved_session,
                    enabled=True,
                    base_rev=session_state.offline_base_rev
                    if session_state.offline_base_rev is not None
                    else cursor.applied_rev,
                    needs_reconciliation=True,
                )
            base_display = (
                session_state.offline_base_rev
                if session_state.offline_base_rev is not None
                else cursor.applied_rev
            )
            return _build(
                allowed=True,
                code="ok_offline_exception",
                server_head=None,
                raw_message=(
                    f"Exceção offline explícita ativa (base rev {base_display}). "
                    "Nenhum rascunho privado será enviado; reconciliação obrigatória "
                    "na reconexão (`mem sync --confirm <head>`)."
                ),
            )
        return _build(
            allowed=False,
            code="server_unreachable",
            server_head=None,
            raw_message=(
                "Servidor indisponível. Modo estrito bloqueia edições offline; "
                "leitura e rascunhos locais (`mem save`) continuam disponíveis. "
                'Para exceção consciente nesta sessão: `mem offline enable --reason "..."`.'
            ),
        )

    server_head = int(str(server_status["head_rev"]))
    server_gen = int(str(server_status["generation"]))
    server_state = str(server_status["state"])
    server_role = Role(str(server_status["role"]))
    store.update_last_known_head(binding, server_head)

    if server_gen != cursor.generation:
        return _build(
            allowed=False,
            code="generation_mismatch",
            server_head=server_head,
            raw_message=(
                f"A geração do projeto mudou no servidor ({cursor.generation} -> {server_gen}). "
                "Edição bloqueada até recuperação do projeto."
            ),
        )
    if server_state != "active":
        return _build(
            allowed=False,
            code="project_not_active",
            server_head=server_head,
            raw_message=f"Projeto não está ativo (estado: {server_state}). Edição bloqueada.",
        )
    if not server_role.can_write():
        return _build(
            allowed=False,
            code="read_only_role",
            server_head=server_head,
            raw_message=f"Papel '{server_role.value}' não possui permissão de escrita.",
        )
    if quarantined_count > 0:
        return _build(
            allowed=False,
            code="quarantined_conflict",
            server_head=server_head,
            raw_message=(
                f"Há {quarantined_count} operação(ões) em quarentena. "
                "Sincronize e resolva com `mem diff` / `mem resolve` antes de editar."
            ),
        )
    if session_state.offline_needs_reconciliation:
        return _build(
            allowed=False,
            code="offline_reconciliation_required",
            server_head=server_head,
            raw_message=(
                "Esta sessão trabalhou em exceção offline e o servidor voltou. "
                f"Execute `mem sync --confirm {server_head}` para reconciliar antes de editar."
            ),
        )
    if cursor.applied_rev < server_head:
        return _build(
            allowed=False,
            code="stale_behind_head",
            server_head=server_head,
            pending=_format_pending_updates(store, binding, reviewed_rev),
            raw_message=(
                f"Contexto atrasado: servidor está na revisão {server_head}, "
                f"cópia local aplicada até {cursor.applied_rev}. "
                f"Execute `mem sync --confirm {server_head}` antes de editar."
            ),
        )
    if reviewed_rev is None or reviewed_rev < cursor.applied_rev:
        return _build(
            allowed=False,
            code="unreviewed_session",
            server_head=server_head,
            pending=_format_pending_updates(store, binding, reviewed_rev),
            raw_message=(
                f"Sessão '{resolved_session}' ainda não confirmou revisão até "
                f"{cursor.applied_rev} (reviewed={reviewed_rev}). "
                f"Execute `mem sync --confirm {cursor.applied_rev}` nesta sessão."
            ),
        )

    return _build(
        allowed=True,
        code="ok",
        server_head=server_head,
        raw_message=(
            f"Contexto validado: head=applied=reviewed={server_head} "
            f"(sessão={resolved_session}). Edição liberada."
        ),
    )


def configure_offline_exception(
    store: LocalMemoryStore,
    *,
    enable: bool,
    reason: str | None = None,
    directory: Path | None = None,
    session_id: str | None = None,
) -> SessionStateRecord:
    """Toggle explicit per-session offline work, marking reconciliation required on reconnect."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    if enable:
        return store.set_offline_exception(
            binding,
            resolved_session,
            enabled=True,
            base_rev=cursor.applied_rev,
            reason=reason or "trabalho offline autorizado explicitamente",
            needs_reconciliation=True,
        )
    return store.set_offline_exception(
        binding,
        resolved_session,
        enabled=False,
        reason=reason,
    )


def configure_optional_capture(
    store: LocalMemoryStore,
    *,
    pause: bool,
    attempt_disable_protection: bool = False,
    directory: Path | None = None,
    session_id: str | None = None,
) -> OptionalCaptureResult:
    """Pause/resume optional local capture only; never bypass mandatory shared-project guards."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    if attempt_disable_protection and binding.mode is BindingMode.REMOTE:
        raise PermissionDeniedError(
            "cannot_bypass_sync_protection",
            "O comando `mem off` pausa apenas captura e resumos locais opcionais e "
            "jamais pode desativar ou contornar as proteções obrigatórias de sincronização "
            "em projetos compartilhados.",
        )

    state = store.set_optional_capture_paused(binding, resolved_session, paused=pause)
    mandatory_active = binding.mode is BindingMode.REMOTE
    if pause:
        msg = (
            "Captura e resumos automáticos locais opcionais pausados nesta sessão. "
            "A proteção obrigatória de sincronização permanece ativa neste projeto compartilhado."
            if mandatory_active
            else "Captura e resumos automáticos locais opcionais pausados neste projeto local."
        )
    else:
        msg = "Captura e resumos automáticos locais opcionais reativados nesta sessão."
    return OptionalCaptureResult(
        session_state=state,
        mode=binding.mode.value,
        mandatory_sync_protection_active=mandatory_active,
        message=msg,
    )


def generate_handoff_draft(
    store: LocalMemoryStore,
    *,
    title: str | None = None,
    body: str | None = None,
    task: str | None = None,
    components: Sequence[str] = (),
    changes: str | None = None,
    tests: str | None = None,
    pending: str | None = None,
    branch: str | None = None,
    commit: str | None = None,
    directory: Path | None = None,
    session_id: str | None = None,
) -> PrivateNoteRecord:
    """Create a strictly local private handoff draft enriched with read-only Git context."""
    binding = store.resolve_binding(directory)
    resolved_session = resolve_session_id(session_id)
    cursor = store.get_or_init_cursor(binding)
    git_snap = inspect_git_workspace(Path(binding.workspace_root))
    resolved_branch = branch or git_snap.branch
    resolved_commit = commit or git_snap.head_commit

    if title is not None and title.strip():
        resolved_title = title.strip()
    elif task is not None and task.strip():
        resolved_title = f"Handoff — {task.strip()}"
    elif resolved_branch:
        resolved_title = f"Handoff — {resolved_branch}"
    else:
        resolved_title = f"Handoff — {binding.project_slug}"

    if body is not None and body.strip():
        resolved_body = body
    else:
        sections = [
            f"Projeto: {binding.project_slug} (base_rev={cursor.applied_rev}, "
            f"sessão={resolved_session})",
            f"Tarefa: {task.strip() if task and task.strip() else 'não informada'}",
            f"Mudanças: {changes.strip() if changes and changes.strip() else 'não informadas'}",
        ]
        if git_snap.available:
            commit_short = resolved_commit[:12] if resolved_commit else "sem commit"
            sections.append(f"Git: branch={resolved_branch or 'n/a'} commit={commit_short}")
            if git_snap.changed_files:
                files_list = ", ".join(git_snap.changed_files[:15])
                sections.append(f"Arquivos modificados (sem commit): {files_list}")
        else:
            sections.append("Git: repositório não detectado neste diretório.")
        sections.append(f"Testes: {tests.strip() if tests and tests.strip() else 'não executados'}")
        pending_text = pending.strip() if pending and pending.strip() else "nenhuma registrada"
        sections.append(f"Pendências: {pending_text}")
        resolved_body = "\n".join(sections)

    payload = MemoryPayload(
        memory_type=MemoryType.HANDOFF,
        title=resolved_title,
        body=resolved_body,
        components=tuple(components),
        task=task,
        branch=resolved_branch,
        commit=resolved_commit,
    )
    return store.create_private_note(binding, payload)
