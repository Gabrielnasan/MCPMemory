"""Safe per-directory project switching and untrusted repo UUID suggestion reader (F10)."""

import json
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import StoredCredentials
from mcpmemory.client.store import (
    BindingMode,
    DirectoryBinding,
    LocalMemoryStore,
    OutboxState,
    normalize_workspace_dir,
    resolve_session_id,
)
from mcpmemory.client.sync_service import connect_remote_project, resolve_remote_project
from mcpmemory.domain.errors import ConflictError, NotFoundError, ValidationDomainError

REPO_SUGGESTION_FILENAMES: tuple[str, ...] = (".mcpmemory.json", ".mcpmemory-project")
_UNTRUSTED_FORBIDDEN_KEYS: tuple[str, ...] = (
    "server_url",
    "server",
    "token",
    "credentials",
    "auto_connect",
    "auto_share",
)


@dataclass(frozen=True)
class RepoProjectSuggestion:
    """Non-authoritative project ID suggestion discovered in a repository file."""

    project_id: UUID
    project_slug: str | None
    source_path: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class SwitchProjectResult:
    """Outcome of switching a workspace binding while preserving prior project queues."""

    previous_project_id: UUID | None
    previous_project_slug: str | None
    binding: DirectoryBinding
    server_head: int
    applied_rev: int
    session_id: str
    preserved_previous_outbox_count: int
    message: str


def _find_suggestion_file(directory: Path) -> Path | None:
    root = normalize_workspace_dir(directory)
    for filename in REPO_SUGGESTION_FILENAMES:
        candidate = root / filename
        if candidate.is_file():
            return candidate
    return None


def read_repo_project_suggestion(directory: Path) -> RepoProjectSuggestion | None:
    """Read an optional repo-local project hint without trusting server URLs or credentials."""
    path = _find_suggestion_file(directory)
    if path is None:
        return None
    raw_text = path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return None

    warnings: list[str] = []
    project_slug: str | None = None
    if path.suffix == ".json":
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValidationDomainError(
                "invalid_repo_suggestion",
                f"Arquivo de sugestão inválido ({path.name}): {exc}",
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationDomainError(
                "invalid_repo_suggestion",
                f"Arquivo de sugestão ({path.name}) deve conter um objeto JSON.",
            )
        for key in _UNTRUSTED_FORBIDDEN_KEYS:
            if key in parsed:
                warnings.append(
                    f"Campo não confiável '{key}' em {path.name} foi ignorado por segurança "
                    "(o servidor e as credenciais vêm apenas da configuração local do usuário)."
                )
        raw_id = parsed.get("project_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValidationDomainError(
                "invalid_repo_suggestion",
                f"Arquivo de sugestão ({path.name}) precisa conter 'project_id' (UUID).",
            )
        raw_slug = parsed.get("project_slug")
        if isinstance(raw_slug, str) and raw_slug.strip():
            project_slug = raw_slug.strip()
        project_id_str = raw_id.strip()
    else:
        project_id_str = raw_text.splitlines()[0].strip()

    try:
        suggested_id = UUID(project_id_str)
    except ValueError as exc:
        raise ValidationDomainError(
            "invalid_repo_suggestion",
            f"UUID inválido em {path.name}: {project_id_str!r}.",
        ) from exc

    return RepoProjectSuggestion(
        project_id=suggested_id,
        project_slug=project_slug,
        source_path=str(path),
        warnings=tuple(warnings),
    )


def _session_is_dirty_for_binding(
    store: LocalMemoryStore,
    binding: DirectoryBinding,
    session_id: str,
) -> bool:
    reviewed_rev = store.get_session_reviewed_rev(binding, session_id)
    if reviewed_rev is not None:
        return True
    row = store._conn.execute(
        """
        SELECT 1 FROM session_state
        WHERE session_id = ? AND server_key = ? AND account_username = ?
            AND project_id = ? AND generation = ?
        """,
        (
            session_id,
            binding.server_key,
            binding.account_username,
            str(binding.project_id),
            binding.generation,
        ),
    ).fetchone()
    return row is not None


def switch_project(
    store: LocalMemoryStore,
    api_client: MemoryApiClient,
    creds: StoredCredentials,
    *,
    identifier: str,
    directory: Path | None = None,
    workspace_id: UUID | None = None,
    session_id: str | None = None,
    new_session_id: str | None = None,
    confirm_clean_session: bool = False,
) -> SwitchProjectResult:
    """Switch a directory binding safely while isolating queues, cursors and session reviews."""
    resolved_dir = normalize_workspace_dir(directory)
    target_project = resolve_remote_project(api_client, identifier, workspace_id=workspace_id)
    target_id = UUID(str(target_project["id"]))
    active_session = resolve_session_id(session_id)

    previous_binding: DirectoryBinding | None = None
    try:
        previous_binding = store.resolve_binding(resolved_dir)
    except NotFoundError:
        previous_binding = None

    preserved_outbox = 0
    prev_id: UUID | None = None
    prev_slug: str | None = None
    effective_session = active_session

    if previous_binding is not None and previous_binding.project_id != target_id:
        prev_id = previous_binding.project_id
        prev_slug = previous_binding.project_slug
        if previous_binding.mode is BindingMode.REMOTE:
            preserved_outbox = len(
                store.list_outbox(
                    previous_binding,
                    states=[
                        OutboxState.APPROVED,
                        OutboxState.PUBLISHED_PENDING_SYNC,
                        OutboxState.QUARANTINED,
                    ],
                )
            )
        dirty = _session_is_dirty_for_binding(store, previous_binding, active_session)
        if new_session_id is not None and new_session_id.strip():
            effective_session = new_session_id.strip()
        elif dirty and not confirm_clean_session:
            raise ConflictError(
                "session_not_clean",
                f"A sessão '{active_session}' já possui contexto do projeto "
                f"'{previous_binding.project_slug}' ({previous_binding.project_id}). "
                "Trocar de projeto exige nova sessão (`--new-session <id>`) ou confirmação "
                "de contexto limpo (`--clean-session`). As filas anteriores permanecerão intactas.",
            )

    new_binding, server_head = connect_remote_project(
        store,
        api_client,
        creds,
        identifier=str(target_id),
        directory=resolved_dir,
        workspace_id=workspace_id,
    )
    cursor = store.get_or_init_cursor(new_binding)
    if prev_id is not None and prev_id != new_binding.project_id:
        msg = (
            f"Diretório alternado de '{prev_slug}' para '{new_binding.project_slug}' "
            f"({new_binding.project_id}). Sessão='{effective_session}'. "
            f"Fila preservada do projeto anterior: {preserved_outbox} operação(ões). "
            "Assinaturas do projeto anterior devem ser encerradas."
        )
    else:
        msg = (
            f"Diretório vinculado a '{new_binding.project_slug}' ({new_binding.project_id}). "
            f"Sessão='{effective_session}'."
        )
    return SwitchProjectResult(
        previous_project_id=prev_id,
        previous_project_slug=prev_slug,
        binding=new_binding,
        server_head=server_head,
        applied_rev=cursor.applied_rev,
        session_id=effective_session,
        preserved_previous_outbox_count=preserved_outbox,
        message=msg,
    )
