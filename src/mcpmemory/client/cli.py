"""Command-line interface entry point for the `mem` executable."""

import argparse
import getpass
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from uuid import UUID

import httpx

from mcpmemory import __version__
from mcpmemory.adapters.git_reader import inspect_git_workspace
from mcpmemory.adapters.hooks import SUPPORTED_AGENTS, SUPPORTED_HOOK_EVENTS, handle_hook_event
from mcpmemory.adapters.installer import (
    detect_installed_agents,
    install_agent_integrations,
    uninstall_agent_integrations,
)
from mcpmemory.adapters.mcp_server import serve_stdio
from mcpmemory.adapters.skills import SUBCOMMANDS
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import (
    StoredCredentials,
    load_credentials,
    save_credentials,
    validate_server_url,
)
from mcpmemory.client.guard import (
    check_write_access,
    configure_offline_exception,
    configure_optional_capture,
    generate_handoff_draft,
)
from mcpmemory.client.project_switch import read_repo_project_suggestion, switch_project
from mcpmemory.client.search import search_memories_unified
from mcpmemory.client.store import (
    BindingMode,
    LocalMemoryStore,
    PrivateNoteRecord,
    SharedEventRecord,
    resolve_session_id,
)
from mcpmemory.client.sync_service import (
    DeletePreview,
    SharePreview,
    bootstrap_from_snapshot,
    build_review_summary,
    compute_draft_diff,
    compute_version_diff,
    confirm_review,
    connect_remote_project,
    get_status_snapshot,
    init_local_project,
    prepare_delete,
    prepare_share,
    publish_approved_delete,
    publish_approved_share,
    pull_cycle,
    pull_until_caught_up,
    resolve_conflict_draft,
    resolve_remote_project,
)
from mcpmemory.domain.errors import (
    AuthenticationError,
    DomainError,
    NotFoundError,
    ValidationDomainError,
)
from mcpmemory.domain.models import Role
from mcpmemory.domain.operations import MemoryPayload, MemoryType
from mcpmemory.graph.models import RelationPayload, RelationType
from mcpmemory.graph.sqlite_queries import get_impact_unified, get_relations_unified
from mcpmemory.retrieval.text_search import SearchFilters

ClientFactory = Callable[[str, str, str | None], MemoryApiClient]


def _default_client_factory(
    server_url: str,
    token: str,
    ca_cert: str | None,
) -> MemoryApiClient:
    return MemoryApiClient(server_url, token, ca_cert=ca_cert)


def _add_project_subcommands(parent_parser: argparse.ArgumentParser) -> None:
    project_subs = parent_parser.add_subparsers(dest="project_action", metavar="<action>")

    list_parser = project_subs.add_parser("list", help="Lista projetos autorizados.")
    list_parser.add_argument("--workspace-id", default=None)
    list_parser.add_argument("--dir", dest="workspace_dir", default=None)
    list_parser.add_argument("--json", action="store_true", dest="as_json")

    create_parser = project_subs.add_parser("create", help="Cria um projeto com UUID novo.")
    create_parser.add_argument("slug")
    create_parser.add_argument("--name", default=None)
    create_parser.add_argument("--workspace-id", default=None)
    create_parser.add_argument("--json", action="store_true", dest="as_json")

    members_parser = project_subs.add_parser("members", help="Lista membros de um projeto.")
    members_parser.add_argument("project")
    members_parser.add_argument("--workspace-id", default=None)
    members_parser.add_argument("--json", action="store_true", dest="as_json")

    add_member_parser = project_subs.add_parser(
        "add-member",
        help="Adiciona ou atualiza o papel de um membro do projeto.",
    )
    add_member_parser.add_argument("project")
    add_member_parser.add_argument("username")
    add_member_parser.add_argument(
        "--role",
        required=True,
        choices=[role.value for role in Role],
    )
    add_member_parser.add_argument("--workspace-id", default=None)
    add_member_parser.add_argument("--json", action="store_true", dest="as_json")

    rm_member_parser = project_subs.add_parser(
        "remove-member",
        help="Revoga imediatamente o acesso de um membro do projeto.",
    )
    rm_member_parser.add_argument("project")
    rm_member_parser.add_argument("username")
    rm_member_parser.add_argument("--workspace-id", default=None)
    rm_member_parser.add_argument("--json", action="store_true", dest="as_json")

    for act, help_txt in (
        ("archive", "Arquiva o projeto bloqueando novas escritas."),
        ("clear", "Limpa o histórico do projeto elevando a geração e zerando revisões."),
        ("delete", "Exclui permanentemente o projeto (UUID nunca é reutilizado)."),
    ):
        p = project_subs.add_parser(act, help=help_txt)
        p.add_argument("project")
        p.add_argument("--confirm-name", required=True)
        p.add_argument("--confirm-id", required=True)
        p.add_argument("--workspace-id", default=None)
        p.add_argument("--json", action="store_true", dest="as_json")

    restore_parser = project_subs.add_parser(
        "restore",
        help="Restaura um projeto arquivado para o estado ativo.",
    )
    restore_parser.add_argument("project")
    restore_parser.add_argument("--workspace-id", default=None)
    restore_parser.add_argument("--json", action="store_true", dest="as_json")

    export_parser = project_subs.add_parser(
        "export",
        help="Exporta memórias ativas e vínculos confirmados em formato JSONL.",
    )
    export_parser.add_argument("project")
    export_parser.add_argument("--output", default=None)
    export_parser.add_argument("--workspace-id", default=None)

    import_parser = project_subs.add_parser(
        "import",
        help="Importa JSONL remapeando pontas de relações e reportando órfãs.",
    )
    import_parser.add_argument("project")
    import_parser.add_argument("--input", dest="input_path", required=True)
    import_parser.add_argument("--workspace-id", default=None)
    import_parser.add_argument("--json", action="store_true", dest="as_json")


def _add_private_subcommands(parent_parser: argparse.ArgumentParser) -> None:
    priv_subs = parent_parser.add_subparsers(dest="private_action", metavar="<action>")

    list_parser = priv_subs.add_parser("list", help="Lista notas privadas locais.")
    list_parser.add_argument("--dir", dest="workspace_dir", default=None)
    list_parser.add_argument("--json", action="store_true", dest="as_json")

    show_parser = priv_subs.add_parser("show", help="Exibe uma nota privada local.")
    show_parser.add_argument("note_id")
    show_parser.add_argument("--dir", dest="workspace_dir", default=None)
    show_parser.add_argument("--json", action="store_true", dest="as_json")

    edit_parser = priv_subs.add_parser(
        "edit",
        help="Edita nota privada local (nunca altera cópias já compartilhadas).",
    )
    edit_parser.add_argument("note_id")
    edit_parser.add_argument("--title", default=None)
    edit_parser.add_argument("--body", default=None)
    edit_parser.add_argument("--component", action="append", dest="components", default=None)
    edit_parser.add_argument("--task", default=None)
    edit_parser.add_argument("--exclusive-key", default=None)
    edit_parser.add_argument("--source-ref", action="append", dest="source_refs", default=None)
    edit_parser.add_argument("--dir", dest="workspace_dir", default=None)
    edit_parser.add_argument("--json", action="store_true", dest="as_json")

    delete_parser = priv_subs.add_parser(
        "delete",
        help="Remove apenas um rascunho privado local.",
    )
    delete_parser.add_argument("note_id")
    delete_parser.add_argument("--dir", dest="workspace_dir", default=None)


def _add_save_arguments(parser: argparse.ArgumentParser, *, default_type: str) -> None:
    parser.add_argument("--title", required=True, help="Título curto da memória.")
    parser.add_argument("--body", required=True, help="Texto detalhado do rascunho privado.")
    if default_type == MemoryType.NOTE.value:
        parser.add_argument(
            "--type",
            dest="memory_type",
            default=default_type,
            choices=[m.value for m in MemoryType],
        )
    parser.add_argument("--component", action="append", dest="components", default=[])
    parser.add_argument("--task", default=None)
    parser.add_argument("--branch", default=None)
    parser.add_argument("--commit", default=None)
    parser.add_argument("--exclusive-key", default=None)
    parser.add_argument("--source-ref", action="append", dest="source_refs", default=[])
    parser.add_argument("--target-memory", default=None)
    parser.add_argument("--expected-version", type=int, default=None)
    parser.add_argument("--dir", dest="workspace_dir", default=None)
    parser.add_argument("--json", action="store_true", dest="as_json")


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="mem",
        description="MCPMemory — memória colaborativa para agentes de IA.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"mem {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")

    init_parser = subparsers.add_parser(
        "init",
        help="Inicializa SQLite local e opcionalmente configura MCP/Skills/Hooks dos agentes.",
    )
    init_parser.add_argument("--slug", default=None)
    init_parser.add_argument("--name", default=None)
    init_parser.add_argument(
        "--install-agents",
        choices=["auto", "claude", "codex", "all"],
        default=None,
        help="Instala MCP, Skills e Hooks para os agentes detectados ou selecionados.",
    )
    init_parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove de forma limpa apenas arquivos/entradas gerenciadas pelo MCPMemory.",
    )
    init_parser.add_argument(
        "--scope",
        choices=["project", "user"],
        default="project",
        help="Escopo da instalação das integrações (project ou user).",
    )
    init_parser.add_argument(
        "--detect",
        action="store_true",
        help="Detecta agentes suportados instalados sem modificar arquivos.",
    )
    init_parser.add_argument("--dir", dest="workspace_dir", default=None)
    init_parser.add_argument("--json", action="store_true", dest="as_json")

    login_parser = subparsers.add_parser(
        "login",
        help="Salva credencial de acesso ao servidor remoto (nunca via prompt do LLM).",
    )
    login_parser.add_argument("--server", required=True, help="URL HTTPS do servidor MCPMemory.")
    login_parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="Lê o token pessoal da entrada padrão (pipe/redirect seguro).",
    )
    login_parser.add_argument(
        "--ca-cert",
        default=None,
        help="Caminho opcional de certificado CA confiável para HTTPS.",
    )
    login_parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="Permite HTTP apenas para localhost/127.0.0.1 em testes locais.",
    )

    connect_parser = subparsers.add_parser(
        "connect",
        help="Vincula o diretório atual a um projeto remoto.",
    )
    connect_parser.add_argument(
        "project",
        nargs="?",
        default=None,
        help="Slug ou UUID do projeto remoto (opcional se houver sugestão local).",
    )
    connect_parser.add_argument(
        "--accept-suggestion",
        action="store_true",
        help="Aceita explicitamente apenas o UUID sugerido pelo repositório (usa seu servidor).",
    )
    connect_parser.add_argument("--workspace-id", default=None)
    connect_parser.add_argument("--dir", dest="workspace_dir", default=None)
    connect_parser.add_argument("--json", action="store_true", dest="as_json")

    switch_parser = subparsers.add_parser(
        "switch",
        help="Alterna o projeto do diretório atual exigindo sessão limpa e preservando filas.",
    )
    switch_parser.add_argument("project", help="Slug ou UUID do projeto de destino.")
    switch_parser.add_argument("--workspace-id", default=None)
    switch_parser.add_argument("--session-id", default=None)
    switch_parser.add_argument("--new-session", default=None)
    switch_parser.add_argument("--clean-session", action="store_true")
    switch_parser.add_argument("--dir", dest="workspace_dir", default=None)
    switch_parser.add_argument("--json", action="store_true", dest="as_json")

    projects_parser = subparsers.add_parser(
        "projects",
        help="Lista, cria projetos autorizados ou gerencia membros.",
    )
    _add_project_subcommands(projects_parser)

    project_parser = subparsers.add_parser(
        "project",
        help="Atalho para operações de projeto (list, create, members, add-member).",
    )
    _add_project_subcommands(project_parser)

    status_parser = subparsers.add_parser(
        "status",
        help="Mostra projeto atual, revisão do servidor (head), applied e reviewed.",
    )
    status_parser.add_argument("--dir", dest="workspace_dir", default=None)
    status_parser.add_argument("--session-id", default=None)
    status_parser.add_argument("--offline", action="store_true")
    status_parser.add_argument("--json", action="store_true", dest="as_json")

    save_parser = subparsers.add_parser(
        "save",
        help="Salva rascunho ou proposta de revisão localmente no SQLite.",
    )
    _add_save_arguments(save_parser, default_type=MemoryType.NOTE.value)

    check_parser = subparsers.add_parser(
        "check",
        help="Valida se a sessão está atualizada antes de editar (exit != 0 bloqueia).",
    )
    check_parser.add_argument("--dir", dest="workspace_dir", default=None)
    check_parser.add_argument("--session-id", default=None)
    check_parser.add_argument(
        "--client-mode",
        choices=["strict", "advisory"],
        default="strict",
    )
    check_parser.add_argument("--json", action="store_true", dest="as_json")

    offline_parser = subparsers.add_parser(
        "offline",
        help="Gerencia exceção offline explícita por sessão (exige reconciliação na reconexão).",
    )
    offline_subs = offline_parser.add_subparsers(dest="offline_action", metavar="<action>")
    offline_enable = offline_subs.add_parser("enable", help="Habilita exceção offline na sessão.")
    offline_enable.add_argument("--reason", default=None)
    offline_enable.add_argument("--dir", dest="workspace_dir", default=None)
    offline_enable.add_argument("--session-id", default=None)
    offline_enable.add_argument("--json", action="store_true", dest="as_json")
    offline_disable = offline_subs.add_parser("disable", help="Desabilita exceção offline.")
    offline_disable.add_argument("--reason", default=None)
    offline_disable.add_argument("--dir", dest="workspace_dir", default=None)
    offline_disable.add_argument("--session-id", default=None)
    offline_disable.add_argument("--json", action="store_true", dest="as_json")
    offline_status = offline_subs.add_parser("status", help="Mostra estado offline da sessão.")
    offline_status.add_argument("--dir", dest="workspace_dir", default=None)
    offline_status.add_argument("--session-id", default=None)
    offline_status.add_argument("--json", action="store_true", dest="as_json")

    off_parser = subparsers.add_parser(
        "off",
        help="Pausa apenas captura/resumos locais opcionais (nunca desativa proteção obrigatória).",
    )
    off_parser.add_argument("--resume", action="store_true")
    off_parser.add_argument(
        "--disable-protection",
        action="store_true",
        help="Tentativa explícita de desligar proteção obrigatória (sempre recusada em equipe).",
    )
    off_parser.add_argument("--dir", dest="workspace_dir", default=None)
    off_parser.add_argument("--session-id", default=None)
    off_parser.add_argument("--json", action="store_true", dest="as_json")

    handoff_parser = subparsers.add_parser(
        "handoff",
        help="Gera rascunho privado de continuidade com contexto Git somente leitura.",
    )
    handoff_parser.add_argument("--title", default=None)
    handoff_parser.add_argument("--body", default=None)
    handoff_parser.add_argument("--task", default=None)
    handoff_parser.add_argument("--component", action="append", dest="components", default=[])
    handoff_parser.add_argument("--changes", default=None)
    handoff_parser.add_argument("--tests", default=None)
    handoff_parser.add_argument("--pending", default=None)
    handoff_parser.add_argument("--branch", default=None)
    handoff_parser.add_argument("--commit", default=None)
    handoff_parser.add_argument("--dir", dest="workspace_dir", default=None)
    handoff_parser.add_argument("--session-id", default=None)
    handoff_parser.add_argument("--json", action="store_true", dest="as_json")

    private_parser = subparsers.add_parser(
        "private",
        help="Lista, exibe, edita ou remove notas privadas locais.",
    )
    _add_private_subcommands(private_parser)

    share_parser = subparsers.add_parser(
        "share",
        help="Abre prévia e envia cópia aprovada (create ou update) para a equipe.",
    )
    share_parser.add_argument("note_id", help="UUID da nota privada local.")
    share_parser.add_argument("--preview", action="store_true")
    share_parser.add_argument("--confirm", default=None, help="Código de confirmação da prévia.")
    share_parser.add_argument(
        "--allow-secret-warning",
        action="store_true",
        help="Permite publicar mesmo com alerta de possível credencial (use apenas em testes).",
    )
    share_parser.add_argument(
        "--sync",
        action="store_true",
        help="Executa pull incremental logo após publicar a operação.",
    )
    share_parser.add_argument("--dir", dest="workspace_dir", default=None)
    share_parser.add_argument("--json", action="store_true", dest="as_json")

    delete_parser = subparsers.add_parser(
        "delete",
        help="Abre prévia e remove memória compartilhada criando tombstone sem conteúdo.",
    )
    delete_parser.add_argument("memory_id", help="UUID da memória compartilhada.")
    delete_parser.add_argument("--preview", action="store_true")
    delete_parser.add_argument("--confirm", default=None, help="Código de confirmação da prévia.")
    delete_parser.add_argument("--dir", dest="workspace_dir", default=None)
    delete_parser.add_argument("--json", action="store_true", dest="as_json")

    diff_parser = subparsers.add_parser(
        "diff",
        help="Compara versões de uma memória ou base/rascunho local vs revisão remota.",
    )
    diff_parser.add_argument("memory_id", nargs="?", default=None)
    diff_parser.add_argument("--note", dest="note_id", default=None)
    diff_parser.add_argument("--from-version", type=int, default=None)
    diff_parser.add_argument("--to-version", type=int, default=None)
    diff_parser.add_argument("--dir", dest="workspace_dir", default=None)
    diff_parser.add_argument("--json", action="store_true", dest="as_json")

    resolve_parser = subparsers.add_parser(
        "resolve",
        help="Atualiza base/versão de rascunho em conflito ou destaca como relato separado.",
    )
    resolve_parser.add_argument("note_id")
    resolve_parser.add_argument("--title", default=None)
    resolve_parser.add_argument("--body", default=None)
    resolve_parser.add_argument("--component", action="append", dest="components", default=None)
    resolve_parser.add_argument("--task", default=None)
    resolve_parser.add_argument("--source-ref", action="append", dest="source_refs", default=None)
    resolve_parser.add_argument("--detach", action="store_true")
    resolve_parser.add_argument("--dir", dest="workspace_dir", default=None)
    resolve_parser.add_argument("--json", action="store_true", dest="as_json")

    pull_parser = subparsers.add_parser(
        "pull",
        help="Baixa novidades em ordem crescente sem sobrescrever rascunhos locais.",
    )
    pull_parser.add_argument("--limit", type=int, default=100)
    pull_parser.add_argument("--single-cycle", action="store_true")
    pull_parser.add_argument(
        "--from-snapshot",
        action="store_true",
        help="Reconstrói o espelho compartilhado a partir de uma fotografia consistente.",
    )
    pull_parser.add_argument("--dir", dest="workspace_dir", default=None)
    pull_parser.add_argument("--json", action="store_true", dest="as_json")

    sync_parser = subparsers.add_parser(
        "sync",
        help="Baixa novidades, exibe resumo e opcionalmente confirma a revisão da sessão.",
    )
    sync_parser.add_argument("--limit", type=int, default=100)
    sync_parser.add_argument("--confirm", type=int, default=None)
    sync_parser.add_argument(
        "--from-snapshot",
        action="store_true",
        help="Reconstrói o espelho compartilhado a partir de uma fotografia consistente.",
    )
    sync_parser.add_argument("--dir", dest="workspace_dir", default=None)
    sync_parser.add_argument("--session-id", default=None)
    sync_parser.add_argument("--json", action="store_true", dest="as_json")

    history_parser = subparsers.add_parser(
        "history",
        help="Lista eventos compartilhados ordenados aplicados localmente.",
    )
    history_parser.add_argument("--limit", type=int, default=None)
    history_parser.add_argument("--dir", dest="workspace_dir", default=None)
    history_parser.add_argument("--json", action="store_true", dest="as_json")

    search_parser = subparsers.add_parser(
        "search",
        help="Busca textual padrão (PostgreSQL tsvector / SQLite FTS5) sem IA ou vetores.",
    )
    search_parser.add_argument("query", help="Texto, ID, tarefa ou símbolo exato.")
    search_parser.add_argument("--component", default=None)
    search_parser.add_argument("--task", default=None)
    search_parser.add_argument("--author", default=None)
    search_parser.add_argument("--type", dest="memory_type", default=None)
    search_parser.add_argument("--since", default=None)
    search_parser.add_argument("--until", default=None)
    search_parser.add_argument("--include-private", action="store_true")
    search_parser.add_argument("--offline", action="store_true")
    search_parser.add_argument(
        "--hybrid",
        action="store_true",
        help="Ativa busca híbrida opcional (embeddings locais sob demanda + RRF).",
    )
    search_parser.add_argument("--model", default=None, help="Nome opcional do modelo local.")
    search_parser.add_argument("--limit", type=int, default=20)
    search_parser.add_argument("--dir", dest="workspace_dir", default=None)
    search_parser.add_argument("--json", action="store_true", dest="as_json")

    emb_parser = subparsers.add_parser(
        "embeddings",
        help="Gerencia índice opcional de embeddings locais (sem APIs pagas).",
    )
    emb_subs = emb_parser.add_subparsers(dest="embeddings_action", required=True)
    emb_idx = emb_subs.add_parser("index", help="Indexa embeddings locais sob demanda.")
    emb_idx.add_argument("--include-private", action="store_true", default=True)
    emb_idx.add_argument("--no-private", action="store_false", dest="include_private")
    emb_idx.add_argument("--model", default=None)
    emb_idx.add_argument("--dir", dest="workspace_dir", default=None)
    emb_idx.add_argument("--json", action="store_true", dest="as_json")
    emb_st = emb_subs.add_parser("status", help="Exibe contagem e ciclo de vida dos embeddings.")
    emb_st.add_argument("--model", default=None)
    emb_st.add_argument("--dir", dest="workspace_dir", default=None)
    emb_st.add_argument("--json", action="store_true", dest="as_json")
    emb_ev = emb_subs.add_parser(
        "eval", help="Avalia busca textual vs híbrida (top-5, latência, memória e idle unload)."
    )
    emb_ev.add_argument("--json", action="store_true", dest="as_json")

    link_parser = subparsers.add_parser(
        "link",
        help="Cria rascunho privado de vínculo explícito entre duas memórias ativas.",
    )
    link_parser.add_argument("source_id")
    link_parser.add_argument("relation_type", choices=[rt.value for rt in RelationType])
    link_parser.add_argument("target_id")
    link_parser.add_argument("--evidence", required=True)
    link_parser.add_argument("--revalidates", default=None)
    link_parser.add_argument("--dir", dest="workspace_dir", default=None)
    link_parser.add_argument("--json", action="store_true", dest="as_json")

    graph_parser = subparsers.add_parser(
        "graph",
        help="Lista vínculos explícitos confirmados de entrada ou saída de uma memória.",
    )
    graph_parser.add_argument("memory_id")
    graph_parser.add_argument("--direction", choices=["in", "out", "both"], default="both")
    graph_parser.add_argument("--type", dest="relation_type", default=None)
    graph_parser.add_argument("--offline", action="store_true")
    graph_parser.add_argument("--dir", dest="workspace_dir", default=None)
    graph_parser.add_argument("--json", action="store_true", dest="as_json")

    impact_parser = subparsers.add_parser(
        "impact",
        help="Analisa dependentes e testes impactados em até dois saltos (grafo SQL explícito).",
    )
    impact_parser.add_argument("memory_id")
    impact_parser.add_argument("--offline", action="store_true")
    impact_parser.add_argument("--dir", dest="workspace_dir", default=None)
    impact_parser.add_argument("--json", action="store_true", dest="as_json")

    mcp_parser = subparsers.add_parser(
        "mcp",
        help="Inicia o servidor MCP local via stdio (JSON-RPC 2.0) para agentes de IA.",
    )
    mcp_parser.add_argument("--dir", dest="workspace_dir", default=None)
    mcp_parser.add_argument("--session-id", default=None)

    hook_parser = subparsers.add_parser(
        "hook",
        help="Executa handler determinístico de hook para Claude Code ou Codex.",
    )
    hook_parser.add_argument("event", choices=list(SUPPORTED_HOOK_EVENTS))
    hook_parser.add_argument("--agent", required=True, choices=list(SUPPORTED_AGENTS))
    hook_parser.add_argument("--dir", dest="workspace_dir", default=None)
    hook_parser.add_argument("--session-id", default=None)

    watch_parser = subparsers.add_parser(
        "watch",
        help="Escuta avisos leves de revisão via SSE com fallback automático para polling.",
    )
    watch_parser.add_argument("--max-events", type=int, default=1)
    watch_parser.add_argument("--max-seconds", type=float, default=5.0)
    watch_parser.add_argument("--dir", dest="workspace_dir", default=None)
    watch_parser.add_argument("--json", action="store_true", dest="as_json")

    help_parser = subparsers.add_parser("help", help="Exibe ajuda dos subcomandos disponíveis.")
    help_parser.add_argument("--dir", dest="workspace_dir", default=None)
    return parser


def _parse_uuid(raw_value: str, *, field_name: str) -> UUID:
    try:
        return UUID(raw_value)
    except ValueError as exc:
        raise DomainError("invalid_uuid", f"{field_name} deve ser um UUID válido.") from exc


def _parse_optional_uuid(raw_value: str | None) -> UUID | None:
    if raw_value is None:
        return None
    return _parse_uuid(raw_value, field_name="workspace-id")


def _parse_dir(raw_value: str | None) -> Path | None:
    if raw_value is None:
        return None
    return Path(raw_value)


def _read_login_token(*, use_stdin: bool) -> str:
    if use_stdin:
        token = sys.stdin.read().strip()
    else:
        if not sys.stdin.isatty():
            raise AuthenticationError(
                "interactive_tty_required",
                "Por segurança, `mem login` exige terminal interativo (ou --token-stdin). "
                "Nunca informe credenciais no prompt de um agente.",
            )
        token = getpass.getpass("Token pessoal (mem_pat_...): ").strip()

    if not token:
        raise AuthenticationError("empty_token", "Nenhum token informado.")
    return token


def _note_to_dict(note: PrivateNoteRecord) -> dict[str, object]:
    return {
        "note_id": str(note.note_id),
        "project_id": str(note.project_id),
        "generation": note.generation,
        "base_rev": note.base_rev,
        "visibility": "private",
        "target_memory_id": str(note.target_memory_id) if note.target_memory_id else None,
        "expected_version": note.expected_version,
        "payload": note.payload.to_canonical_dict(),
        "created_at": note.created_at,
        "updated_at": note.updated_at,
    }


def _event_to_dict(ev: SharedEventRecord) -> dict[str, object]:
    return {
        "rev": ev.rev,
        "generation": ev.generation,
        "operation_id": str(ev.operation_id),
        "kind": ev.kind,
        "actor_username": ev.actor_username,
        "memory_id": str(ev.memory_id),
        "item_version": ev.item_version,
        "base_rev": ev.base_rev,
        "type": ev.memory_type,
        "title": ev.title,
        "body": ev.body,
        "components": list(ev.components),
        "task": ev.task,
        "branch": ev.branch,
        "commit": ev.commit,
        "exclusive_key": ev.exclusive_key,
        "source_refs": list(ev.source_refs),
        "purged_at": ev.purged_at,
        "created_at": ev.created_at,
    }


def _preview_to_dict(preview: SharePreview) -> dict[str, object]:
    return {
        "server_key": preview.server_key,
        "account_username": preview.account_username,
        "project_id": str(preview.project_id),
        "project_slug": preview.project_slug,
        "project_name": preview.project_name,
        "audience": preview.audience,
        "generation": preview.generation,
        "base_rev": preview.base_rev,
        "kind": preview.kind.value,
        "note_id": str(preview.note_id),
        "target_memory_id": str(preview.target_memory_id) if preview.target_memory_id else None,
        "expected_version": preview.expected_version,
        "payload": preview.payload.to_canonical_dict(),
        "secret_findings": [
            {
                "rule_id": item.rule_id,
                "field": item.field,
                "description": item.description,
            }
            for item in preview.secret_findings
        ],
        "approval_digest": preview.approval_digest,
    }


def _delete_preview_to_dict(preview: DeletePreview) -> dict[str, object]:
    return {
        "server_key": preview.server_key,
        "account_username": preview.account_username,
        "project_id": str(preview.project_id),
        "project_slug": preview.project_slug,
        "project_name": preview.project_name,
        "audience": preview.audience,
        "generation": preview.generation,
        "base_rev": preview.base_rev,
        "memory_id": str(preview.memory_id),
        "expected_version": preview.expected_version,
        "current_title": preview.current_title,
        "approval_digest": preview.approval_digest,
    }


def _print_preview(preview: SharePreview) -> None:
    print("Prévia de compartilhamento (somente leitura — nada foi enviado):")
    print(f"  Operação: {preview.kind.value}")
    print(f"  Destino: {preview.server_key} / {preview.project_slug} ({preview.project_id})")
    print(f"  Conta: {preview.account_username}")
    print(f"  Público: {preview.audience}")
    print(f"  Geração: {preview.generation} | base_rev: {preview.base_rev}")
    if preview.target_memory_id is not None:
        print(f"  Alvo: {preview.target_memory_id} (esperado v{preview.expected_version})")
    print(f"  Nota privada: {preview.note_id}")
    print(f"  Tipo: {preview.payload.memory_type.value}")
    print(f"  Título: {preview.payload.title}")
    print(f"  Corpo: {preview.payload.body}")
    if preview.payload.components:
        print(f"  Componentes: {', '.join(preview.payload.components)}")
    if preview.payload.task:
        print(f"  Tarefa: {preview.payload.task}")
    if preview.payload.exclusive_key:
        print(f"  Chave exclusiva: {preview.payload.exclusive_key}")
    if preview.payload.source_refs:
        print(f"  Fontes: {', '.join(preview.payload.source_refs)}")
    if preview.secret_findings:
        print("  ALERTAS DE CREDENCIAIS:")
        for finding in preview.secret_findings:
            print(f"    - [{finding.field}] {finding.description} ({finding.rule_id})")
    print(f"  Código de confirmação: {preview.approval_digest}")
    print(f"  Para confirmar: mem share {preview.note_id} --confirm {preview.approval_digest}")


def _print_delete_preview(preview: DeletePreview) -> None:
    print("Prévia de remoção (somente leitura — nada foi enviado):")
    print(f"  Destino: {preview.server_key} / {preview.project_slug} ({preview.project_id})")
    print(f"  Memória: {preview.memory_id} (versão esperada v{preview.expected_version})")
    print(f"  Título atual: {preview.current_title or '(sem título)'}")
    print(f"  base_rev: {preview.base_rev}")
    print("  Efeito: expurga o texto de todas as versões e mantém apenas o tombstone.")
    print(f"  Código de confirmação: {preview.approval_digest}")
    print(f"  Para confirmar: mem delete {preview.memory_id} --confirm {preview.approval_digest}")


def _cmd_init(args: argparse.Namespace) -> int:
    directory = _parse_dir(args.workspace_dir)
    resolved_dir = (directory or Path.cwd()).resolve()

    if args.detect:
        detections = detect_installed_agents(workspace_dir=resolved_dir)
        if args.as_json:
            print(
                json.dumps(
                    [
                        {
                            "agent": d.agent,
                            "installed": d.installed,
                            "binary_path": d.binary_path,
                            "config_dir_exists": d.config_dir_exists,
                            "support_level": d.support_level,
                            "message": d.message,
                        }
                        for d in detections
                    ]
                )
            )
            return 0
        for det in detections:
            print(det.message)
        return 0

    if args.uninstall:
        targets = args.install_agents or "all"
        report = uninstall_agent_integrations(
            workspace_dir=resolved_dir,
            agents=targets,
            scope=args.scope,
        )
        if args.as_json:
            print(
                json.dumps(
                    {
                        "action": report.action,
                        "scope": report.scope,
                        "agents": list(report.agents),
                        "changed_files": list(report.changed_files),
                        "removed_files": list(report.removed_files),
                        "support_level": report.support_level,
                        "message": report.message,
                    }
                )
            )
            return 0
        print(report.message)
        return 0

    with LocalMemoryStore() as store:
        binding = init_local_project(
            store,
            directory=directory,
            slug=args.slug,
            name=args.name,
        )

    integration_report = None
    if args.install_agents is not None:
        integration_report = install_agent_integrations(
            workspace_dir=Path(binding.workspace_root),
            agents=args.install_agents,
            scope=args.scope,
        )

    if args.as_json:
        payload: dict[str, object] = {
            "mode": binding.mode.value,
            "workspace_root": binding.workspace_root,
            "project_id": str(binding.project_id),
            "project_slug": binding.project_slug,
            "project_name": binding.project_name,
            "generation": binding.generation,
        }
        if integration_report is not None:
            payload["integrations"] = {
                "action": integration_report.action,
                "scope": integration_report.scope,
                "agents": list(integration_report.agents),
                "changed_files": list(integration_report.changed_files),
                "support_level": integration_report.support_level,
                "message": integration_report.message,
            }
        print(json.dumps(payload))
        return 0
    print(
        f"Projeto local inicializado: {binding.project_slug} ({binding.project_id}) "
        f"em {binding.workspace_root}"
    )
    print("Modo local individual ativo (SQLite, sem Docker ou servidor remoto).")
    if integration_report is not None:
        print(integration_report.message)
    return 0


def _cmd_login(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    server_url = validate_server_url(
        args.server,
        allow_insecure_http=bool(args.allow_insecure_http),
    )
    token = _read_login_token(use_stdin=bool(args.token_stdin))
    with client_factory(server_url, token, args.ca_cert) as client:
        me = client.get_me()

    username = str(me["username"])
    saved_path = save_credentials(
        StoredCredentials(
            server_url=server_url,
            token=token,
            username=username,
            ca_cert=args.ca_cert,
        )
    )
    print(f"Autenticado como {username} em {server_url}.")
    print(f"Credenciais salvas em {saved_path}.")
    return 0


def _cmd_connect(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    identifier: str | None = args.project
    suggestion_warnings: tuple[str, ...] = ()
    if identifier is None:
        suggestion = read_repo_project_suggestion(directory or Path.cwd())
        if suggestion is None:
            raise ValidationDomainError(
                "missing_project_identifier",
                "Informe <project> ou crie um arquivo de sugestão `.mcpmemory.json`.",
            )
        suggestion_warnings = suggestion.warnings
        if not args.accept_suggestion:
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "connected": False,
                            "suggested_project_id": str(suggestion.project_id),
                            "suggested_project_slug": suggestion.project_slug,
                            "source_path": suggestion.source_path,
                            "warnings": list(suggestion.warnings),
                        },
                        ensure_ascii=False,
                    )
                )
                return 0
            print(
                f"Sugestão encontrada em {suggestion.source_path}: "
                f"{suggestion.project_id} (nenhum vínculo criado)."
            )
            for warn in suggestion.warnings:
                print(f"Aviso de segurança: {warn}")
            print("Para confirmar usando seu servidor confiável, execute:")
            print("  mem connect --accept-suggestion")
            return 0
        identifier = str(suggestion.project_id)

    creds = load_credentials()
    workspace_id = _parse_optional_uuid(args.workspace_id)
    with (
        LocalMemoryStore() as store,
        client_factory(creds.server_url, creds.token, creds.ca_cert) as client,
    ):
        binding, head_rev = connect_remote_project(
            store,
            client,
            creds,
            identifier=identifier,
            directory=directory,
            workspace_id=workspace_id,
        )
        cursor = store.get_or_init_cursor(binding)
    if args.as_json:
        print(
            json.dumps(
                {
                    "mode": binding.mode.value,
                    "server_url": binding.server_key,
                    "username": binding.account_username,
                    "workspace_root": binding.workspace_root,
                    "project_id": str(binding.project_id),
                    "project_slug": binding.project_slug,
                    "project_name": binding.project_name,
                    "generation": binding.generation,
                    "applied_rev": cursor.applied_rev,
                    "server_head": head_rev,
                    "warnings": list(suggestion_warnings),
                }
            )
        )
        return 0
    for warn in suggestion_warnings:
        print(f"Aviso de segurança: {warn}")
    print(
        f"Diretório {binding.workspace_root} vinculado a "
        f"{binding.project_slug} ({binding.project_id}) "
        f"gen={binding.generation} head={head_rev} applied={cursor.applied_rev}."
    )
    return 0


def _cmd_switch(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    creds = load_credentials()
    workspace_id = _parse_optional_uuid(args.workspace_id)
    with (
        LocalMemoryStore() as store,
        client_factory(creds.server_url, creds.token, creds.ca_cert) as client,
    ):
        result = switch_project(
            store,
            client,
            creds,
            identifier=args.project,
            directory=_parse_dir(args.workspace_dir),
            workspace_id=workspace_id,
            session_id=args.session_id,
            new_session_id=args.new_session,
            confirm_clean_session=bool(args.clean_session),
        )
    if args.as_json:
        print(
            json.dumps(
                {
                    "previous_project_id": (
                        str(result.previous_project_id) if result.previous_project_id else None
                    ),
                    "previous_project_slug": result.previous_project_slug,
                    "project_id": str(result.binding.project_id),
                    "project_slug": result.binding.project_slug,
                    "workspace_root": result.binding.workspace_root,
                    "generation": result.binding.generation,
                    "server_head": result.server_head,
                    "applied_rev": result.applied_rev,
                    "session_id": result.session_id,
                    "preserved_previous_outbox_count": result.preserved_previous_outbox_count,
                    "message": result.message,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print(result.message)
    return 0


def _cmd_projects(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    creds = load_credentials()
    action = args.project_action or "list"
    as_json = bool(getattr(args, "as_json", False))
    workspace_id = _parse_optional_uuid(getattr(args, "workspace_id", None))

    with client_factory(creds.server_url, creds.token, creds.ca_cert) as client:
        if action == "list":
            projects = client.list_projects(workspace_id=workspace_id)
            bound_project_id: str | None = None
            try:
                with LocalMemoryStore() as store:
                    bound = store.resolve_binding(_parse_dir(getattr(args, "workspace_dir", None)))
                    bound_project_id = str(bound.project_id)
            except DomainError:
                bound_project_id = None
            if as_json:
                annotated = [
                    {**project, "is_current": str(project["id"]) == bound_project_id}
                    for project in projects
                ]
                print(json.dumps(annotated))
                return 0
            if not projects:
                print("Nenhum projeto encontrado.")
                return 0
            for project in projects:
                marker = " [vinculado]" if str(project["id"]) == bound_project_id else ""
                print(
                    f"{project['slug']} ({project['id']}) "
                    f"workspace={project['workspace_slug']} "
                    f"role={project['role']} "
                    f"gen={project['generation']} "
                    f"head={project['head_rev']} "
                    f"state={project['state']}{marker}"
                )
            return 0

        if action == "create":
            project = client.create_project(
                slug=args.slug,
                name=args.name,
                workspace_id=workspace_id,
            )
            if as_json:
                print(json.dumps(project))
                return 0
            print(
                f"Projeto criado: {project['slug']} ({project['id']}) "
                f"workspace={project['workspace_slug']} "
                f"role={project['role']} "
                f"gen={project['generation']} "
                f"head={project['head_rev']}"
            )
            return 0

        if action == "members":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            members = client.list_project_members(UUID(str(project["id"])))
            if as_json:
                print(json.dumps(members))
                return 0
            for member in members:
                print(f"{member['username']} ({member['display_name']}) role={member['role']}")
            return 0

        if action == "add-member":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            member = client.upsert_project_member(
                UUID(str(project["id"])),
                username=args.username,
                role=args.role,
            )
            if as_json:
                print(json.dumps(member))
                return 0
            print(
                f"Membro atualizado em {project['slug']}: "
                f"{member['username']} role={member['role']}"
            )
            return 0

        if action == "remove-member":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            res = client.remove_project_member(UUID(str(project["id"])), args.username)
            if as_json:
                print(json.dumps(res))
                return 0
            print(f"Membro removido de {project['slug']}: {args.username}")
            return 0

        if action in {"archive", "clear", "delete"}:
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            pid = UUID(str(project["id"]))
            confirm_id = _parse_uuid(args.confirm_id, field_name="confirm-id")
            if action == "archive":
                res = client.archive_project(
                    pid, confirm_name=args.confirm_name, confirm_project_id=confirm_id
                )
            elif action == "clear":
                res = client.clear_project(
                    pid, confirm_name=args.confirm_name, confirm_project_id=confirm_id
                )
            else:
                res = client.delete_project(
                    pid, confirm_name=args.confirm_name, confirm_project_id=confirm_id
                )
            if as_json:
                print(json.dumps(res))
                return 0
            print(
                f"Ação '{action}' concluída em {res['slug']} ({res['project_id']}): "
                f"state={res['state']} gen={res['generation']} head={res['head_rev']}."
            )
            return 0

        if action == "restore":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            res = client.restore_project(UUID(str(project["id"])))
            if as_json:
                print(json.dumps(res))
                return 0
            print(f"Projeto restaurado: {res['slug']} (state={res['state']}).")
            return 0

        if action == "export":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            jsonl_text = client.export_project_jsonl(UUID(str(project["id"])))
            if args.output:
                Path(args.output).write_text(jsonl_text, encoding="utf-8")
                print(f"Exportação JSONL salva em {args.output}.")
            else:
                sys.stdout.write(jsonl_text)
            return 0

        if action == "import":
            project = resolve_remote_project(client, args.project, workspace_id=workspace_id)
            jsonl_text = Path(args.input_path).read_text(encoding="utf-8")
            report = client.import_project_jsonl(UUID(str(project["id"])), jsonl_text)
            if as_json:
                print(json.dumps(report))
                return 0
            print(
                f"Importação concluída: memórias={report['imported_memories']} "
                f"relações={report['imported_relations']} "
                f"órfãs={len(report['orphan_relations'])}."
            )
            return 0

    raise DomainError("unknown_action", f"Ação de projeto desconhecida: {action}")


def _cmd_status(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        api_client: MemoryApiClient | None = None
        if binding.mode is BindingMode.REMOTE and not args.offline:
            try:
                creds = load_credentials()
                api_client = client_factory(creds.server_url, creds.token, creds.ca_cert)
            except DomainError:
                api_client = None
        try:
            snap = get_status_snapshot(
                store,
                api_client,
                directory=directory,
                session_id=args.session_id,
            )
            session_state = store.get_session_state(snap.binding, snap.session_id)
            git_snap = inspect_git_workspace(Path(snap.binding.workspace_root))
        finally:
            if api_client is not None:
                api_client.close()

    if args.as_json:
        print(
            json.dumps(
                {
                    "mode": snap.binding.mode.value,
                    "workspace_root": snap.binding.workspace_root,
                    "server_key": snap.binding.server_key,
                    "account_username": snap.binding.account_username,
                    "project_id": str(snap.binding.project_id),
                    "project_slug": snap.binding.project_slug,
                    "generation": snap.binding.generation,
                    "session_id": snap.session_id,
                    "device_id": session_state.device_id,
                    "applied_rev": snap.applied_rev,
                    "reviewed_rev": snap.reviewed_rev,
                    "last_known_head": snap.last_known_head,
                    "server_head": snap.server_head,
                    "server_state": snap.server_state,
                    "server_role": snap.server_role,
                    "private_notes_count": snap.private_notes_count,
                    "shared_memories_count": snap.shared_memories_count,
                    "pending_approved_count": snap.pending_approved_count,
                    "pending_sync_count": snap.pending_sync_count,
                    "quarantined_count": snap.quarantined_count,
                    "optional_capture_paused": session_state.optional_capture_paused,
                    "offline_exception_active": session_state.offline_override_enabled,
                    "offline_needs_reconciliation": session_state.offline_needs_reconciliation,
                    "git": {
                        "available": git_snap.available,
                        "branch": git_snap.branch,
                        "head_commit": git_snap.head_commit,
                        "has_uncommitted_changes": git_snap.has_uncommitted_changes,
                        "warning": git_snap.warning,
                    },
                    "offline_error": snap.offline_error,
                    "edit_ready": snap.edit_ready,
                    "status_label": snap.status_label,
                }
            )
        )
        return 0

    head_display = str(snap.server_head) if snap.server_head is not None else "n/a"
    reviewed_display = str(snap.reviewed_rev) if snap.reviewed_rev is not None else "nenhuma"
    print(f"Projeto: {snap.binding.project_slug} ({snap.binding.project_id})")
    print(f"Modo: {snap.binding.mode.value} | Estado: {snap.status_label}")
    print(
        f"Revisões: head={head_display} applied={snap.applied_rev} "
        f"reviewed={reviewed_display} (sessão={snap.session_id}, device={session_state.device_id})"
    )
    print(
        f"Itens: privados={snap.private_notes_count} "
        f"compartilhados={snap.shared_memories_count} "
        f"aguardando_sync={snap.pending_sync_count} "
        f"quarentena={snap.quarantined_count}"
    )
    if session_state.optional_capture_paused:
        print("Captura opcional: pausada (proteção obrigatória de equipe permanece ativa).")
    if session_state.offline_override_enabled or session_state.offline_needs_reconciliation:
        print(
            f"Offline: override={session_state.offline_override_enabled} "
            f"reconciliação_pendente={session_state.offline_needs_reconciliation}"
        )
    if git_snap.available:
        commit_short = git_snap.head_commit[:12] if git_snap.head_commit else "sem commit"
        print(
            f"Git: branch={git_snap.branch or 'n/a'} commit={commit_short} "
            f"dirty={git_snap.has_uncommitted_changes}"
        )
    if snap.offline_error:
        print(f"Aviso: {snap.offline_error}")
    return 0


def _cmd_save(args: argparse.Namespace, *, default_type: str) -> int:
    memory_type = MemoryType(getattr(args, "memory_type", default_type))
    target_memory_id = (
        _parse_uuid(args.target_memory, field_name="target-memory") if args.target_memory else None
    )
    expected_version: int | None = args.expected_version
    exclusive_key: str | None = args.exclusive_key
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(_parse_dir(args.workspace_dir))
        if target_memory_id is not None:
            shared = store.get_shared_memory(binding, target_memory_id)
            if expected_version is None:
                if shared is None:
                    raise NotFoundError(
                        "memory_not_found",
                        "Memória alvo não encontrada na cópia local. Execute `mem sync` "
                        "ou informe --expected-version.",
                    )
                expected_version = shared.current_version
            if exclusive_key is None and shared is not None:
                exclusive_key = shared.exclusive_key
        payload = MemoryPayload(
            memory_type=memory_type,
            title=args.title,
            body=args.body,
            components=tuple(args.components or ()),
            task=args.task,
            branch=args.branch,
            commit=args.commit,
            exclusive_key=exclusive_key,
            source_refs=tuple(args.source_refs or ()),
        )
        note = store.create_private_note(
            binding,
            payload,
            target_memory_id=target_memory_id,
            expected_version=expected_version,
        )
    if args.as_json:
        print(json.dumps(_note_to_dict(note)))
        return 0
    suffix = (
        f" target={note.target_memory_id}@v{note.expected_version}"
        if note.target_memory_id is not None
        else ""
    )
    print(
        f"Rascunho privado salvo: {note.note_id} "
        f"({note.payload.memory_type.value}) base_rev={note.base_rev}{suffix} "
        f"título='{note.payload.title}'"
    )
    return 0


def _cmd_private(args: argparse.Namespace) -> int:
    action = args.private_action or "list"
    directory = _parse_dir(getattr(args, "workspace_dir", None))
    as_json = bool(getattr(args, "as_json", False))

    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        if action == "list":
            notes = store.list_private_notes(binding)
            if as_json:
                print(json.dumps([_note_to_dict(note) for note in notes]))
                return 0
            if not notes:
                print("Nenhuma nota privada encontrada neste projeto.")
                return 0
            for note in notes:
                print(
                    f"{note.note_id} [{note.payload.memory_type.value}] "
                    f"base_rev={note.base_rev} {note.payload.title}"
                )
            return 0

        note_id = _parse_uuid(args.note_id, field_name="note_id")
        if action == "show":
            note = store.get_private_note(binding, note_id)
            if as_json:
                print(json.dumps(_note_to_dict(note)))
                return 0
            print(f"ID: {note.note_id} (privado)")
            print(f"Tipo: {note.payload.memory_type.value} | base_rev: {note.base_rev}")
            if note.target_memory_id is not None:
                print(f"Alvo de revisão: {note.target_memory_id} (v{note.expected_version})")
            if note.payload.exclusive_key:
                print(f"Chave exclusiva: {note.payload.exclusive_key}")
            print(f"Título: {note.payload.title}")
            print(f"Corpo: {note.payload.body}")
            return 0

        if action == "edit":
            edit_kwargs: dict[str, object] = {}
            if args.exclusive_key is not None:
                edit_kwargs["exclusive_key"] = args.exclusive_key
            note = store.update_private_note(
                binding,
                note_id,
                title=args.title,
                body=args.body,
                components=args.components,
                task=args.task,
                source_refs=args.source_refs,
                **edit_kwargs,  # type: ignore[arg-type]
            )
            if as_json:
                print(json.dumps(_note_to_dict(note)))
                return 0
            print(f"Nota privada atualizada: {note.note_id} '{note.payload.title}'")
            return 0

        if action == "delete":
            store.delete_private_note(binding, note_id)
            print(f"Rascunho privado removido localmente: {note_id}")
            return 0

    raise DomainError("unknown_action", f"Ação privada desconhecida: {action}")


def _cmd_share(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    note_id = _parse_uuid(args.note_id, field_name="note_id")
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        preview = prepare_share(store, note_id=note_id, directory=directory)
        if args.preview:
            if args.as_json:
                print(json.dumps(_preview_to_dict(preview)))
            else:
                _print_preview(preview)
            return 0

        confirmed_digest = args.confirm
        if confirmed_digest is None:
            if not sys.stdin.isatty():
                raise ValidationDomainError(
                    "confirmation_required",
                    "Compartilhamento requer confirmação humana explícita "
                    "(use --preview para inspecionar e --confirm <código> para enviar).",
                )
            _print_preview(preview)
            confirmed_digest = input("Digite o código de confirmação para enviar: ").strip()

        creds = load_credentials()
        with client_factory(creds.server_url, creds.token, creds.ca_cert) as client:
            result = publish_approved_share(
                store,
                client,
                note_id=note_id,
                confirmed_digest=confirmed_digest,
                directory=directory,
                allow_secret_warning=bool(args.allow_secret_warning),
            )
            pull_result = (
                pull_until_caught_up(store, client, directory=directory) if args.sync else None
            )

    if args.as_json:
        output: dict[str, object] = {
            "operation_id": str(result.operation_id),
            "memory_id": str(result.memory_id),
            "source_note_id": str(result.source_note_id) if result.source_note_id else None,
            "kind": result.kind.value,
            "event_rev": result.event_rev,
            "item_version": result.item_version,
            "head_at_commit": result.head_at_commit,
            "previous_head": result.previous_head,
            "applied_rev": result.applied_rev,
            "behind_at_submit": result.behind_at_submit,
            "sync_required": result.sync_required,
            "pending_count": result.pending_count,
            "message": result.message,
        }
        if pull_result is not None:
            output["synced_applied_rev"] = pull_result.applied_after
        print(json.dumps(output))
        return 0

    print(result.message)
    if pull_result is not None:
        print(
            f"Sincronização concluída: applied={pull_result.applied_after} "
            f"({pull_result.events_applied} evento(s) aplicado(s))."
        )
    return 0


def _cmd_delete(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    memory_id = _parse_uuid(args.memory_id, field_name="memory_id")
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        preview = prepare_delete(store, memory_id=memory_id, directory=directory)
        if args.preview:
            if args.as_json:
                print(json.dumps(_delete_preview_to_dict(preview)))
            else:
                _print_delete_preview(preview)
            return 0

        confirmed_digest = args.confirm
        if confirmed_digest is None:
            if not sys.stdin.isatty():
                raise ValidationDomainError(
                    "confirmation_required",
                    "Remoção compartilhada requer confirmação humana explícita "
                    "(use --preview para inspecionar e --confirm <código> para remover).",
                )
            _print_delete_preview(preview)
            confirmed_digest = input("Digite o código de confirmação para remover: ").strip()

        creds = load_credentials()
        with client_factory(creds.server_url, creds.token, creds.ca_cert) as client:
            result = publish_approved_delete(
                store,
                client,
                memory_id=memory_id,
                confirmed_digest=confirmed_digest,
                directory=directory,
            )

    if args.as_json:
        print(
            json.dumps(
                {
                    "operation_id": str(result.operation_id),
                    "memory_id": str(result.memory_id),
                    "kind": result.kind.value,
                    "event_rev": result.event_rev,
                    "item_version": result.item_version,
                    "head_at_commit": result.head_at_commit,
                    "applied_rev": result.applied_rev,
                    "message": result.message,
                }
            )
        )
        return 0
    print(result.message)
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        if args.note_id is not None:
            result = compute_draft_diff(
                store,
                note_id=_parse_uuid(args.note_id, field_name="note_id"),
                directory=directory,
            )
        elif args.memory_id is not None:
            result = compute_version_diff(
                store,
                memory_id=_parse_uuid(args.memory_id, field_name="memory_id"),
                from_version=args.from_version,
                to_version=args.to_version,
                directory=directory,
            )
        else:
            raise ValidationDomainError(
                "missing_diff_target",
                "Informe <memory_id> ou --note <note_id>.",
            )

    if args.as_json:
        print(
            json.dumps(
                {
                    "mode": result.mode,
                    "conflict_status": result.conflict_status,
                    "memory_id": str(result.memory_id) if result.memory_id else None,
                    "note_id": str(result.note_id) if result.note_id else None,
                    "base_label": result.base_label,
                    "left_label": result.left_label,
                    "right_label": result.right_label,
                    "unified_diff": result.unified_diff,
                    "guidance": result.guidance,
                }
            )
        )
        return 0

    print(f"Diff ({result.mode}) | status={result.conflict_status}")
    if result.base_label:
        print(f"  Base: {result.base_label}")
    print(f"  Origem: {result.left_label}")
    print(f"  Alvo: {result.right_label}")
    if result.unified_diff:
        print(result.unified_diff.rstrip("\n"))
    print(result.guidance)
    return 0


def _cmd_resolve(args: argparse.Namespace) -> int:
    note_id = _parse_uuid(args.note_id, field_name="note_id")
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        note = resolve_conflict_draft(
            store,
            note_id=note_id,
            directory=directory,
            title=args.title,
            body=args.body,
            components=args.components,
            task=args.task,
            source_refs=args.source_refs,
            detach_as_new=bool(args.detach),
        )
    if args.as_json:
        print(json.dumps(_note_to_dict(note)))
        return 0
    if note.target_memory_id is None:
        print(
            f"Rascunho {note.note_id} destacado como criação independente "
            f"(base_rev={note.base_rev}). Execute `mem share {note.note_id} --preview`."
        )
    else:
        print(
            f"Rascunho {note.note_id} atualizado para revisar {note.target_memory_id} "
            f"(base_rev={note.base_rev}, expected_version={note.expected_version}). "
            f"Execute `mem share {note.note_id} --preview`."
        )
    return 0


def _cmd_pull(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    creds = load_credentials()
    with (
        LocalMemoryStore() as store,
        client_factory(creds.server_url, creds.token, creds.ca_cert) as client,
    ):
        result = (
            bootstrap_from_snapshot(store, client, directory=directory, page_limit=args.limit)
            if args.from_snapshot
            else (
                pull_cycle(store, client, directory=directory, page_limit=args.limit)
                if args.single_cycle
                else pull_until_caught_up(store, client, directory=directory, page_limit=args.limit)
            )
        )
    if args.as_json:
        print(
            json.dumps(
                {
                    "applied_before": result.applied_before,
                    "applied_after": result.applied_after,
                    "cycle_until": result.cycle_until,
                    "server_head_after": result.server_head_after,
                    "events_applied": result.events_applied,
                    "pages_fetched": result.pages_fetched,
                    "cycles_executed": result.cycles_executed,
                    "more_available": result.more_available,
                }
            )
        )
        return 0
    print(
        f"Pull concluído: applied={result.applied_after} "
        f"head={result.server_head_after} "
        f"eventos={result.events_applied} páginas={result.pages_fetched}"
    )
    return 0


def _cmd_sync(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    creds = load_credentials()
    with (
        LocalMemoryStore() as store,
        client_factory(creds.server_url, creds.token, creds.ca_cert) as client,
    ):
        pull_result = (
            bootstrap_from_snapshot(store, client, directory=directory, page_limit=args.limit)
            if args.from_snapshot
            else pull_until_caught_up(
                store,
                client,
                directory=directory,
                page_limit=args.limit,
            )
        )
        summary = build_review_summary(store, directory=directory, session_id=args.session_id)
        confirmation = None
        if args.confirm is not None:
            confirmation = confirm_review(
                store,
                client,
                confirmed_rev=args.confirm,
                directory=directory,
                session_id=args.session_id,
            )

    if args.as_json:
        payload: dict[str, object] = {
            "applied_before": pull_result.applied_before,
            "applied_after": pull_result.applied_after,
            "server_head_after": pull_result.server_head_after,
            "events_applied": pull_result.events_applied,
            "session_id": summary.session_id,
            "reviewed_rev": confirmation.reviewed_rev if confirmation else summary.reviewed_rev,
            "concurrent_detected": summary.concurrent_detected,
            "summary": summary.message,
            "edit_ready": confirmation.edit_ready if confirmation else False,
            "confirmation_reason": confirmation.reason if confirmation else None,
        }
        print(json.dumps(payload))
        return 0

    print(
        f"Sincronização: {pull_result.applied_before} -> {pull_result.applied_after} "
        f"(server_head={pull_result.server_head_after}, "
        f"eventos={pull_result.events_applied})."
    )
    print(summary.message)
    if confirmation is not None:
        print(confirmation.reason)
    return 0


def _cmd_check(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    client_supports_hooks = args.client_mode == "strict"
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        api_client: MemoryApiClient | None = None
        if binding.mode is BindingMode.REMOTE:
            try:
                creds = load_credentials()
                api_client = client_factory(creds.server_url, creds.token, creds.ca_cert)
            except DomainError:
                api_client = None
        try:
            result = check_write_access(
                store,
                api_client,
                directory=directory,
                session_id=args.session_id,
                client_supports_hooks=client_supports_hooks,
            )
        finally:
            if api_client is not None:
                api_client.close()

    if args.as_json:
        print(
            json.dumps(
                {
                    "allowed": result.allowed,
                    "code": result.code,
                    "protection_level": result.protection_level,
                    "mode": result.mode,
                    "session_id": result.session_id,
                    "device_id": result.device_id,
                    "workspace_root": result.workspace_root,
                    "project_slug": result.project_slug,
                    "project_id": str(result.project_id),
                    "generation": result.generation,
                    "applied_rev": result.applied_rev,
                    "reviewed_rev": result.reviewed_rev,
                    "server_head": result.server_head,
                    "quarantined_count": result.quarantined_count,
                    "offline_exception_active": result.offline_exception_active,
                    "offline_needs_reconciliation": result.offline_needs_reconciliation,
                    "optional_capture_paused": result.optional_capture_paused,
                    "git": {
                        "available": result.git_snapshot.available,
                        "repo_root": result.git_snapshot.repo_root,
                        "branch": result.git_snapshot.branch,
                        "head_commit": result.git_snapshot.head_commit,
                        "has_uncommitted_changes": result.git_snapshot.has_uncommitted_changes,
                        "changed_files": list(result.git_snapshot.changed_files),
                        "warning": result.git_snapshot.warning,
                    },
                    "commit_warnings": [
                        {
                            "commit_sha": item.commit_sha,
                            "status": item.status,
                            "warning": item.warning,
                        }
                        for item in result.commit_warnings
                    ],
                    "pending_updates": list(result.pending_updates_summary),
                    "message": result.message,
                }
            )
        )
        return 0 if result.allowed else 1

    status_word = "LIBERADO" if result.allowed else "BLOQUEADO"
    head_display = str(result.server_head) if result.server_head is not None else "n/a"
    reviewed_display = str(result.reviewed_rev) if result.reviewed_rev is not None else "nenhuma"
    print(f"Check: {status_word} ({result.code}) | proteção={result.protection_level}")
    print(
        f"Projeto: {result.project_slug} | head={head_display} "
        f"applied={result.applied_rev} reviewed={reviewed_display} "
        f"(sessão={result.session_id})"
    )
    print(result.message)
    if result.pending_updates_summary:
        print("Pendências de revisão:")
        for line in result.pending_updates_summary:
            print(f"  - {line}")
    for warn in result.commit_warnings:
        if warn.warning:
            print(f"Aviso Git: {warn.warning}")
    if result.git_snapshot.warning:
        print(f"Aviso Git: {result.git_snapshot.warning}")
    return 0 if result.allowed else 1


def _cmd_offline(args: argparse.Namespace) -> int:
    action = args.offline_action or "status"
    directory = _parse_dir(getattr(args, "workspace_dir", None))
    as_json = bool(getattr(args, "as_json", False))
    session_id = getattr(args, "session_id", None)
    with LocalMemoryStore() as store:
        if action == "status":
            binding = store.resolve_binding(directory)
            resolved_session = resolve_session_id(session_id)
            state = store.get_session_state(binding, resolved_session)
        elif action == "enable":
            state = configure_offline_exception(
                store,
                enable=True,
                reason=args.reason,
                directory=directory,
                session_id=session_id,
            )
        elif action == "disable":
            state = configure_offline_exception(
                store,
                enable=False,
                reason=args.reason,
                directory=directory,
                session_id=session_id,
            )
        else:
            raise DomainError("unknown_action", f"Ação offline desconhecida: {action}")

    if as_json:
        print(
            json.dumps(
                {
                    "session_id": state.session_id,
                    "device_id": state.device_id,
                    "offline_override_enabled": state.offline_override_enabled,
                    "offline_base_rev": state.offline_base_rev,
                    "offline_reason": state.offline_reason,
                    "offline_needs_reconciliation": state.offline_needs_reconciliation,
                }
            )
        )
        return 0
    print(
        f"Exceção offline (sessão={state.session_id}): "
        f"ativa={state.offline_override_enabled} "
        f"base_rev={state.offline_base_rev} "
        f"reconciliação_pendente={state.offline_needs_reconciliation}"
    )
    return 0


def _cmd_off(args: argparse.Namespace) -> int:
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        result = configure_optional_capture(
            store,
            pause=not bool(args.resume),
            attempt_disable_protection=bool(args.disable_protection),
            directory=directory,
            session_id=args.session_id,
        )
    if args.as_json:
        print(
            json.dumps(
                {
                    "session_id": result.session_state.session_id,
                    "mode": result.mode,
                    "optional_capture_paused": result.session_state.optional_capture_paused,
                    "mandatory_sync_protection_active": result.mandatory_sync_protection_active,
                    "message": result.message,
                }
            )
        )
        return 0
    print(result.message)
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    with LocalMemoryStore() as store:
        note = generate_handoff_draft(
            store,
            title=args.title,
            body=args.body,
            task=args.task,
            components=tuple(args.components or ()),
            changes=args.changes,
            tests=args.tests,
            pending=args.pending,
            branch=args.branch,
            commit=args.commit,
            directory=_parse_dir(args.workspace_dir),
            session_id=args.session_id,
        )
    if args.as_json:
        print(json.dumps(_note_to_dict(note)))
        return 0
    print(
        f"Rascunho privado de handoff salvo: {note.note_id} "
        f"base_rev={note.base_rev} título='{note.payload.title}'"
    )
    return 0


def _cmd_search(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    filters = SearchFilters(
        query=args.query,
        component=args.component,
        task=args.task,
        author=args.author,
        memory_type=args.memory_type,
        since=args.since,
        until=args.until,
        limit=args.limit,
        include_private=bool(args.include_private),
    )
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        api_client: MemoryApiClient | None = None
        if binding.mode is BindingMode.REMOTE and not args.offline:
            try:
                creds = load_credentials()
                api_client = client_factory(creds.server_url, creds.token, creds.ca_cert)
            except DomainError:
                api_client = None
        hybrid_used: bool | None = None
        fallback_reason: str | None = None
        try:
            if getattr(args, "hybrid", False):
                from mcpmemory.client.search import hybrid_search_memories_unified
                from mcpmemory.retrieval.embeddings import create_local_embedder

                embedder = None
                try:
                    embedder = create_local_embedder(
                        model_name=getattr(args, "model", None),
                        start_timer=False,
                    )
                    report = hybrid_search_memories_unified(
                        store,
                        api_client,
                        filters=filters,
                        embedder=embedder,
                        directory=directory,
                    )
                finally:
                    if embedder is not None:
                        embedder.unload()
                result = report.result
                hybrid_used = report.hybrid_used
                fallback_reason = report.fallback_reason
            else:
                result = search_memories_unified(
                    store, api_client, filters=filters, directory=directory
                )
        finally:
            if api_client is not None:
                api_client.close()

    if args.as_json:
        out_payload: dict[str, object] = {
            "query": result.query,
            "source": result.source,
            "project_id": str(result.project_id),
            "generation": result.generation,
            "applied_rev": result.applied_rev,
            "server_head": result.server_head,
            "hits": [
                {
                    "visibility": h.visibility,
                    "source": h.source,
                    "memory_id": str(h.memory_id),
                    "title": h.title,
                    "snippet": h.snippet,
                    "type": h.memory_type,
                    "author_username": h.author_username,
                    "components": list(h.components),
                    "task": h.task,
                    "branch": h.branch,
                    "commit": h.commit,
                    "version": h.current_version,
                    "rev": h.event_rev,
                    "applied_rev": h.applied_rev,
                    "match_reason": h.match_reason,
                    "tier": h.tier,
                    "rank_score": h.rank_score,
                }
                for h in result.hits
            ],
        }
        if hybrid_used is not None:
            out_payload["hybrid_used"] = hybrid_used
            out_payload["fallback_reason"] = fallback_reason
        print(json.dumps(out_payload, ensure_ascii=False))
        return 0
    if not result.hits:
        print(
            f"Nenhum resultado para '{result.query}' "
            f"(fonte={result.source}, applied={result.applied_rev})."
        )
        return 0
    print(
        f"Busca: '{result.query}' | fonte={result.source} | applied={result.applied_rev} | "
        f"resultados={len(result.hits)}"
    )
    for hit in result.hits:
        ver = f"v{hit.current_version}" if hit.current_version is not None else "rascunho"
        print(
            f"  [{hit.visibility}/{hit.match_reason}] {hit.title} "
            f"(id={hit.memory_id}, {ver}, rev={hit.event_rev}, autor={hit.author_username})"
        )
        print(f"    {hit.snippet}")
    return 0


def _cmd_link(args: argparse.Namespace) -> int:
    source_id = _parse_uuid(args.source_id, field_name="source_id")
    target_id = _parse_uuid(args.target_id, field_name="target_id")
    rel_type = RelationType(args.relation_type)
    revalidates_id = (
        _parse_uuid(args.revalidates, field_name="revalidates") if args.revalidates else None
    )
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        src = store.get_shared_memory(binding, source_id)
        tgt = store.get_shared_memory(binding, target_id)
        if src is None or tgt is None:
            raise NotFoundError(
                "invalid_relation_endpoint",
                "Ambas as pontas devem existir na cópia compartilhada local. "
                "Execute `mem sync` antes de propor o vínculo.",
            )
        expected_version: int | None = None
        if revalidates_id is not None:
            rel_mem = store.get_shared_memory(binding, revalidates_id)
            if rel_mem is None:
                raise NotFoundError(
                    "relation_not_found",
                    f"Relação alvo não encontrada na cópia local: {revalidates_id}.",
                )
            expected_version = rel_mem.current_version
        rel_payload = RelationPayload(
            source_id=source_id,
            source_version=src.current_version,
            relation_type=rel_type,
            target_id=target_id,
            target_version=tgt.current_version,
            evidence=args.evidence,
        ).normalized()
        title = f"{src.title or source_id} {rel_type.value} {tgt.title or target_id}"[:200]
        payload = MemoryPayload(
            memory_type=MemoryType.RELATION,
            title=title,
            body=rel_payload.evidence,
            relation=rel_payload,
        )
        note = store.create_private_note(
            binding,
            payload,
            target_memory_id=revalidates_id,
            expected_version=expected_version,
        )
    if args.as_json:
        print(json.dumps(_note_to_dict(note), ensure_ascii=False))
        return 0
    print(
        f"Rascunho privado de vínculo salvo: {note.note_id} "
        f"({rel_type.value} v{src.current_version}->v{tgt.current_version}). "
        f"Use `mem share {note.note_id} --preview` para revisar e publicar."
    )
    return 0


def _cmd_graph(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    memory_id = _parse_uuid(args.memory_id, field_name="memory_id")
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        api_client: MemoryApiClient | None = None
        if binding.mode is BindingMode.REMOTE and not args.offline:
            try:
                creds = load_credentials()
                api_client = client_factory(creds.server_url, creds.token, creds.ca_cert)
            except DomainError:
                api_client = None
        try:
            source, pid, gen, applied_rev, relations = get_relations_unified(
                store,
                api_client,
                memory_id=memory_id,
                direction=args.direction,
                relation_type=args.relation_type,
                directory=directory,
            )
        finally:
            if api_client is not None:
                api_client.close()
    msg = (
        "nenhuma dependência registrada"
        if not relations
        else f"{len(relations)} vínculo(s) confirmado(s)."
    )
    if args.as_json:
        print(
            json.dumps(
                {
                    "source": source,
                    "project_id": str(pid),
                    "generation": gen,
                    "memory_id": str(memory_id),
                    "direction": args.direction,
                    "relation_type": args.relation_type.upper() if args.relation_type else None,
                    "applied_rev": applied_rev,
                    "relations": [
                        {
                            "relation_id": str(r.relation_id),
                            "current_version": r.current_version,
                            "source_id": str(r.source_id),
                            "source_version": r.source_version,
                            "source_title": r.source_title,
                            "relation_type": r.relation_type.value,
                            "target_id": str(r.target_id),
                            "target_version": r.target_version,
                            "target_title": r.target_title,
                            "evidence": r.evidence,
                            "author_username": r.author_username,
                            "event_rev": r.event_rev,
                            "state": r.state.value,
                        }
                        for r in relations
                    ],
                    "message": msg,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print(f"Grafo ({source}, applied={applied_rev}): {msg}")
    for rel in relations:
        src_lbl = rel.source_title or str(rel.source_id)
        tgt_lbl = rel.target_title or str(rel.target_id)
        print(
            f"  - {src_lbl} (v{rel.source_version}) -[{rel.relation_type.value}]-> "
            f"{tgt_lbl} (v{rel.target_version}) | evidência: {rel.evidence}"
        )
    return 0


def _cmd_impact(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    memory_id = _parse_uuid(args.memory_id, field_name="memory_id")
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        api_client: MemoryApiClient | None = None
        if binding.mode is BindingMode.REMOTE and not args.offline:
            try:
                creds = load_credentials()
                api_client = client_factory(creds.server_url, creds.token, creds.ca_cert)
            except DomainError:
                api_client = None
        try:
            source, result = get_impact_unified(
                store, api_client, memory_id=memory_id, directory=directory
            )
        finally:
            if api_client is not None:
                api_client.close()
    if args.as_json:
        print(
            json.dumps(
                {
                    "source": source,
                    "project_id": str(result.project_id),
                    "generation": result.generation,
                    "memory_id": str(result.root_memory_id),
                    "max_hops": result.max_hops,
                    "applied_rev": result.applied_rev,
                    "truncated": result.truncated,
                    "impacted": [
                        {
                            "memory_id": str(node.memory_id),
                            "title": node.title,
                            "type": node.memory_type,
                            "current_version": node.current_version,
                            "min_hops": node.min_hops,
                            "paths": [
                                {
                                    "steps": [
                                        {
                                            "relation_id": str(s.relation_id),
                                            "relation_type": s.relation_type.value,
                                            "from_id": str(s.from_id),
                                            "to_id": str(s.to_id),
                                            "to_title": s.to_title,
                                            "to_type": s.to_type,
                                            "to_version": s.to_version,
                                            "evidence": s.evidence,
                                            "event_rev": s.event_rev,
                                        }
                                        for s in p.steps
                                    ]
                                }
                                for p in node.paths
                            ],
                        }
                        for node in result.impacted
                    ],
                    "message": result.message,
                },
                ensure_ascii=False,
            )
        )
        return 0
    print(f"Impacto ({source}, applied={result.applied_rev}): {result.message}")
    for node in result.impacted:
        print(
            f"  - {node.title} ({node.memory_type}, v{node.current_version}, "
            f"min_hops={node.min_hops}, caminhos={len(node.paths)})"
        )
        for p in node.paths:
            chain = " -> ".join(f"{s.relation_type.value}:{s.to_title}" for s in p.steps)
            print(f"      caminho: {chain}")
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    directory = _parse_dir(args.workspace_dir)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        events = store.list_shared_events(binding, after_rev=0, limit=args.limit)
    if args.as_json:
        print(json.dumps([_event_to_dict(ev) for ev in events]))
        return 0
    if not events:
        print("Nenhum evento compartilhado aplicado localmente.")
        return 0
    for ev in events:
        title = ev.title if ev.title is not None else "(item removido)"
        print(
            f"rev={ev.rev} kind={ev.kind} v{ev.item_version} "
            f"actor={ev.actor_username} id={ev.memory_id} {title}"
        )
    return 0


def _cmd_hook(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    raw = sys.stdin.read().strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValidationDomainError(
                "invalid_hook_payload",
                f"Payload JSON de hook inválido: {exc}",
            ) from exc
        if not isinstance(parsed, dict):
            raise ValidationDomainError(
                "invalid_hook_payload",
                "Payload de hook deve ser um objeto JSON.",
            )
    else:
        parsed = {}
    outcome = handle_hook_event(
        args.event,
        agent=args.agent,
        payload=parsed,
        directory=_parse_dir(args.workspace_dir),
        session_id=args.session_id,
        client_factory=client_factory,
    )
    print(json.dumps(outcome.response, ensure_ascii=False))
    return outcome.exit_code


def _cmd_watch(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    directory = _parse_dir(args.workspace_dir)
    creds = load_credentials()
    with (
        LocalMemoryStore() as store,
        client_factory(creds.server_url, creds.token, creds.ca_cert) as client,
    ):
        binding = store.resolve_binding(directory)
        cursor = store.get_or_init_cursor(binding)
        mode, events = client.poll_or_stream_updates(
            binding.project_id,
            generation=binding.generation,
            after=cursor.applied_rev,
            max_events=args.max_events,
            max_seconds=args.max_seconds,
        )
        for item in events:
            if item.get("event") == "revoked":
                store.invalidate_revoked_mirror(binding)
                break
    if args.as_json:
        print(json.dumps({"transport": mode, "events": events}))
        return 0
    print(f"Watch ({mode}): {len(events)} evento(s) recebido(s).")
    return 0


def _cmd_embeddings(args: argparse.Namespace) -> int:
    from mcpmemory.client.search import index_local_embeddings
    from mcpmemory.retrieval.embeddings import create_local_embedder
    from mcpmemory.retrieval.evaluation import default_leds_eval_dataset, evaluate_search_methods

    action = args.embeddings_action
    if action == "eval":
        docs, cases = default_leds_eval_dataset()
        report = evaluate_search_methods(docs, cases)
        payload = {
            "cases_evaluated": report.cases_evaluated,
            "model_name": report.model_name,
            "model_revision": report.model_revision,
            "dimensions": report.dimensions,
            "unloaded_after_idle": report.unloaded_after_idle,
            "textual": {
                "hit_at_5": report.textual.hit_at_5,
                "recall_at_5": report.textual.recall_at_5,
                "precision_at_5": report.textual.precision_at_5,
                "mrr": report.textual.mrr,
                "avg_latency_ms": report.textual.avg_latency_ms,
                "peak_memory_kib": report.textual.peak_memory_kib,
            },
            "hybrid": {
                "hit_at_5": report.hybrid.hit_at_5,
                "recall_at_5": report.hybrid.recall_at_5,
                "precision_at_5": report.hybrid.precision_at_5,
                "mrr": report.hybrid.mrr,
                "avg_latency_ms": report.hybrid.avg_latency_ms,
                "peak_memory_kib": report.hybrid.peak_memory_kib,
            },
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        print(
            f"Avaliação ({report.cases_evaluated} casos, "
            f"{report.model_name}@{report.model_revision}):\n"
            f"  Textual: hit@5={report.textual.hit_at_5} mrr={report.textual.mrr} "
            f"lat={report.textual.avg_latency_ms}ms pico={report.textual.peak_memory_kib}KiB\n"
            f"  Híbrida: hit@5={report.hybrid.hit_at_5} mrr={report.hybrid.mrr} "
            f"lat={report.hybrid.avg_latency_ms}ms pico={report.hybrid.peak_memory_kib}KiB\n"
            f"  Idle unload confirmado: {report.unloaded_after_idle}"
        )
        return 0

    directory = _parse_dir(args.workspace_dir)
    embedder = create_local_embedder(model_name=args.model, start_timer=False)
    with LocalMemoryStore() as store:
        binding = store.resolve_binding(directory)
        if action == "status":
            counts = store.count_embeddings(
                binding,
                model_name=embedder.spec.model_name,
                model_revision=embedder.spec.model_revision,
            )
            st = embedder.status()
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "model_name": st.model_name,
                            "model_revision": st.model_revision,
                            "dimensions": st.dimensions,
                            "is_loaded": st.is_loaded,
                            "counts": counts,
                        }
                    )
                )
                return 0
            print(
                f"Embeddings ({st.model_name}@{st.model_revision}, dim={st.dimensions}): "
                f"shared={counts['shared']} private={counts['private']} loaded={st.is_loaded}"
            )
            return 0

        try:
            summary = index_local_embeddings(
                store,
                embedder,
                directory=directory,
                include_private=bool(args.include_private),
            )
        finally:
            embedder.unload()
    if args.as_json:
        print(json.dumps({**summary, "is_loaded_after": embedder.is_loaded}))
        return 0
    print(
        f"Indexação concluída: shared={summary['shared_indexed']} "
        f"private={summary['private_indexed']} (loaded={embedder.is_loaded})."
    )
    return 0


def _cmd_help(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    parser.print_help()
    print("\nSubcomandos unificados no chat (Skills Claude Code / Codex):")
    for spec in SUBCOMMANDS:
        example = f' (ex.: "{spec.natural_examples[0]}")' if spec.natural_examples else ""
        print(f"  - {spec.name}: {spec.summary}{example}")
    resolved_dir = (_parse_dir(getattr(args, "workspace_dir", None)) or Path.cwd()).resolve()
    print("\nEstado das integrações detectadas:")
    for det in detect_installed_agents(workspace_dir=resolved_dir):
        print(f"  - {det.message}")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
) -> int:
    """Run the `mem` CLI and return a POSIX exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2

    resolved_factory = client_factory or _default_client_factory
    try:
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "login":
            return _cmd_login(args, resolved_factory)
        if args.command == "connect":
            return _cmd_connect(args, resolved_factory)
        if args.command == "switch":
            return _cmd_switch(args, resolved_factory)
        if args.command in {"projects", "project"}:
            return _cmd_projects(args, resolved_factory)
        if args.command == "status":
            return _cmd_status(args, resolved_factory)
        if args.command == "check":
            return _cmd_check(args, resolved_factory)
        if args.command == "offline":
            return _cmd_offline(args)
        if args.command == "off":
            return _cmd_off(args)
        if args.command == "save":
            return _cmd_save(args, default_type=MemoryType.NOTE.value)
        if args.command == "handoff":
            return _cmd_handoff(args)
        if args.command == "private":
            return _cmd_private(args)
        if args.command == "share":
            return _cmd_share(args, resolved_factory)
        if args.command == "delete":
            return _cmd_delete(args, resolved_factory)
        if args.command == "diff":
            return _cmd_diff(args)
        if args.command == "resolve":
            return _cmd_resolve(args)
        if args.command == "pull":
            return _cmd_pull(args, resolved_factory)
        if args.command == "sync":
            return _cmd_sync(args, resolved_factory)
        if args.command == "search":
            return _cmd_search(args, resolved_factory)
        if args.command == "embeddings":
            return _cmd_embeddings(args)
        if args.command == "link":
            return _cmd_link(args)
        if args.command == "graph":
            return _cmd_graph(args, resolved_factory)
        if args.command == "impact":
            return _cmd_impact(args, resolved_factory)
        if args.command == "history":
            return _cmd_history(args)
        if args.command == "mcp":
            return serve_stdio(
                workspace_dir=_parse_dir(args.workspace_dir),
                session_id=args.session_id,
                client_factory=resolved_factory,
            )
        if args.command == "hook":
            return _cmd_hook(args, resolved_factory)
        if args.command == "watch":
            return _cmd_watch(args, resolved_factory)
        if args.command == "help":
            return _cmd_help(parser, args)
        parser.print_help()
        return 2
    except (DomainError, httpx.HTTPError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
