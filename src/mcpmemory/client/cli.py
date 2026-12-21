"""Command-line interface entry point for the `mem` executable."""

import argparse
import getpass
import json
import sys
from collections.abc import Callable, Sequence
from uuid import UUID

import httpx

from mcpmemory import __version__
from mcpmemory.client.api_client import MemoryApiClient
from mcpmemory.client.credentials import (
    StoredCredentials,
    load_credentials,
    save_credentials,
    validate_server_url,
)
from mcpmemory.domain.errors import AuthenticationError, DomainError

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
    list_parser.add_argument("--json", action="store_true", dest="as_json")

    create_parser = project_subs.add_parser("create", help="Cria um projeto com UUID novo.")
    create_parser.add_argument("slug")
    create_parser.add_argument("--name", default=None)
    create_parser.add_argument("--workspace-id", default=None)
    create_parser.add_argument("--json", action="store_true", dest="as_json")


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

    projects_parser = subparsers.add_parser(
        "projects",
        help="Lista ou cria projetos autorizados.",
    )
    _add_project_subcommands(projects_parser)

    project_parser = subparsers.add_parser(
        "project",
        help="Atalho para operações de projeto (list, create).",
    )
    _add_project_subcommands(project_parser)

    return parser


def _parse_optional_uuid(raw_value: str | None) -> UUID | None:
    if raw_value is None:
        return None
    try:
        return UUID(raw_value)
    except ValueError as exc:
        raise DomainError("invalid_uuid", "workspace-id deve ser um UUID válido.") from exc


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


def _cmd_projects(
    args: argparse.Namespace,
    client_factory: ClientFactory,
) -> int:
    creds = load_credentials()
    action = args.project_action or "list"
    as_json = bool(getattr(args, "as_json", False))
    workspace_id = _parse_optional_uuid(getattr(args, "workspace_id", None))

    with client_factory(creds.server_url, creds.token, creds.ca_cert) as client:
        if action == "list":
            projects = client.list_projects(workspace_id=workspace_id)
            if as_json:
                print(json.dumps(projects))
                return 0
            if not projects:
                print("Nenhum projeto encontrado.")
                return 0
            for project in projects:
                print(
                    f"{project['slug']} ({project['id']}) "
                    f"workspace={project['workspace_slug']} "
                    f"role={project['role']} "
                    f"gen={project['generation']} "
                    f"head={project['head_rev']} "
                    f"state={project['state']}"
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

    raise DomainError("unknown_action", f"Ação de projeto desconhecida: {action}")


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
        if args.command == "login":
            return _cmd_login(args, resolved_factory)
        if args.command in {"projects", "project"}:
            return _cmd_projects(args, resolved_factory)
        parser.print_help()
        return 2
    except (DomainError, httpx.HTTPError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 1
