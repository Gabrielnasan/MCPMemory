"""Server-side administrative CLI for provisioning users, workspaces and tokens."""

import argparse
import json
import os
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from mcpmemory.domain.errors import DomainError
from mcpmemory.domain.models import Role, validate_slug, validate_username
from mcpmemory.domain.tokens import generate_personal_access_token


def _load_sqlalchemy() -> tuple[Any, Any]:
    try:
        from sqlalchemy import create_engine, text
    except ImportError as exc:
        msg = (
            "Dependências de servidor não instaladas. "
            "Instale com: uv sync --extra server (ou pip install 'mcpmemory[server]')."
        )
        raise RuntimeError(msg) from exc
    return create_engine, text


def _resolve_database_url(explicit_url: str | None) -> str:
    url = (explicit_url or os.environ.get("MEM_MIGRATION_DATABASE_URL", "")).strip()
    if not url:
        msg = "URL de banco administrativo não informada (defina MEM_MIGRATION_DATABASE_URL)."
        raise RuntimeError(msg)
    return url


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mem-server-admin",
        description="CLI administrativa do servidor MCPMemory (executa sob mem_owner).",
    )
    parser.add_argument("--database-url", default=None, help=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="command", required=True)

    bootstrap = subparsers.add_parser(
        "bootstrap-user",
        help="Cria ou reutiliza usuário, opcionalmente associa a workspace e emite token.",
    )
    bootstrap.add_argument("--username", required=True)
    bootstrap.add_argument("--display-name", required=True)
    bootstrap.add_argument("--workspace", default=None)
    bootstrap.add_argument("--workspace-name", default=None)
    bootstrap.add_argument(
        "--workspace-role",
        choices=[role.value for role in Role],
        default=Role.OWNER.value,
    )
    bootstrap.add_argument("--token-label", default="default")
    bootstrap.add_argument("--expires-days", type=int, default=None)
    bootstrap.add_argument("--json", action="store_true", dest="as_json")

    issue = subparsers.add_parser("issue-token", help="Emite novo token pessoal para um usuário.")
    issue.add_argument("--username", required=True)
    issue.add_argument("--label", required=True)
    issue.add_argument("--expires-days", type=int, default=None)
    issue.add_argument("--json", action="store_true", dest="as_json")

    revoke = subparsers.add_parser("revoke-token", help="Revoga tokens pelo prefixo.")
    revoke.add_argument("--prefix", required=True)

    exp_tomb = subparsers.add_parser(
        "export-tombstones",
        help="Exporta ledger JSON de limpezas, exclusões de projeto e memórias removidas.",
    )
    exp_tomb.add_argument("--output", default=None)

    reapply = subparsers.add_parser(
        "reapply-lifecycle",
        help="Reaplica de forma idempotente limpezas e exclusões após restauração isolada.",
    )
    reapply.add_argument("--ledger", required=True)

    verify = subparsers.add_parser(
        "verify-purged",
        help="Verifica ausência de conteúdo ou jobs residuais em itens/projetos excluídos.",
    )
    verify.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _compute_expiry(expires_days: int | None) -> datetime | None:
    if expires_days is None:
        return None
    if expires_days <= 0:
        msg = "--expires-days deve ser um inteiro positivo."
        raise ValueError(msg)
    return datetime.now(tz=UTC) + timedelta(days=expires_days)


def _cmd_bootstrap_user(args: argparse.Namespace, database_url: str) -> int:
    create_engine, text = _load_sqlalchemy()
    username = validate_username(args.username)
    display_name = args.display_name.strip()
    if not display_name:
        msg = "--display-name não pode ser vazio."
        raise ValueError(msg)
    workspace_slug = validate_slug(args.workspace) if args.workspace else None
    workspace_name = args.workspace_name.strip() if args.workspace_name else (workspace_slug or "")
    expires_at = _compute_expiry(args.expires_days)
    generated = generate_personal_access_token()

    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            existing_user = conn.execute(
                text("SELECT id FROM users WHERE username = :username"),
                {"username": username},
            ).scalar()
            if existing_user is None:
                user_id = uuid.uuid4()
                conn.execute(
                    text(
                        """
                        INSERT INTO users (id, username, display_name, status)
                        VALUES (:id, :username, :display_name, 'active')
                        """
                    ),
                    {"id": user_id, "username": username, "display_name": display_name},
                )
            else:
                user_id = uuid.UUID(str(existing_user))

            workspace_id: uuid.UUID | None = None
            if workspace_slug is not None:
                existing_ws = conn.execute(
                    text("SELECT id FROM workspaces WHERE slug = :slug"),
                    {"slug": workspace_slug},
                ).scalar()
                if existing_ws is None:
                    workspace_id = uuid.uuid4()
                    conn.execute(
                        text(
                            """
                            INSERT INTO workspaces (id, slug, name, created_by)
                            VALUES (:id, :slug, :name, :created_by)
                            """
                        ),
                        {
                            "id": workspace_id,
                            "slug": workspace_slug,
                            "name": workspace_name,
                            "created_by": user_id,
                        },
                    )
                else:
                    workspace_id = uuid.UUID(str(existing_ws))

                conn.execute(
                    text(
                        """
                        INSERT INTO workspace_memberships (workspace_id, user_id, role)
                        VALUES (:workspace_id, :user_id, :role)
                        ON CONFLICT (workspace_id, user_id)
                        DO UPDATE SET role = EXCLUDED.role
                        """
                    ),
                    {
                        "workspace_id": workspace_id,
                        "user_id": user_id,
                        "role": args.workspace_role,
                    },
                )

            token_id = uuid.uuid4()
            conn.execute(
                text(
                    """
                    INSERT INTO personal_access_tokens (
                        id, user_id, label, token_prefix, token_hash, expires_at
                    )
                    VALUES (
                        :id, :user_id, :label, :token_prefix, :token_hash, :expires_at
                    )
                    """
                ),
                {
                    "id": token_id,
                    "user_id": user_id,
                    "label": args.token_label,
                    "token_prefix": generated.token_prefix,
                    "token_hash": generated.token_hash,
                    "expires_at": expires_at,
                },
            )
    finally:
        engine.dispose()

    payload = {
        "user_id": str(user_id),
        "username": username,
        "workspace_id": str(workspace_id) if workspace_id else None,
        "workspace_slug": workspace_slug,
        "token_prefix": generated.token_prefix,
        "token": generated.plaintext,
    }
    if args.as_json:
        print(json.dumps(payload))
    else:
        print(f"Usuário: {username} ({user_id})")
        if workspace_slug and workspace_id:
            print(f"Workspace: {workspace_slug} ({workspace_id}) [{args.workspace_role}]")
        print(f"Token prefix: {generated.token_prefix}")
        print(f"Token (exibido apenas uma vez): {generated.plaintext}")
    return 0


def _cmd_issue_token(args: argparse.Namespace, database_url: str) -> int:
    create_engine, text = _load_sqlalchemy()
    username = validate_username(args.username)
    expires_at = _compute_expiry(args.expires_days)
    generated = generate_personal_access_token()

    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            user_id_raw = conn.execute(
                text("SELECT id FROM users WHERE username = :username AND status = 'active'"),
                {"username": username},
            ).scalar()
            if user_id_raw is None:
                msg = f"Usuário ativo não encontrado: {username}"
                raise ValueError(msg)
            user_id = uuid.UUID(str(user_id_raw))
            token_id = uuid.uuid4()
            conn.execute(
                text(
                    """
                    INSERT INTO personal_access_tokens (
                        id, user_id, label, token_prefix, token_hash, expires_at
                    )
                    VALUES (
                        :id, :user_id, :label, :token_prefix, :token_hash, :expires_at
                    )
                    """
                ),
                {
                    "id": token_id,
                    "user_id": user_id,
                    "label": args.label,
                    "token_prefix": generated.token_prefix,
                    "token_hash": generated.token_hash,
                    "expires_at": expires_at,
                },
            )
    finally:
        engine.dispose()

    payload = {
        "user_id": str(user_id),
        "username": username,
        "token_prefix": generated.token_prefix,
        "token": generated.plaintext,
    }
    if args.as_json:
        print(json.dumps(payload))
    else:
        print(f"Token prefix: {generated.token_prefix}")
        print(f"Token (exibido apenas uma vez): {generated.plaintext}")
    return 0


def _cmd_revoke_token(args: argparse.Namespace, database_url: str) -> int:
    create_engine, text = _load_sqlalchemy()
    prefix = args.prefix.strip()
    if len(prefix) < 8:
        msg = "--prefix deve ter pelo menos 8 caracteres."
        raise ValueError(msg)

    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE personal_access_tokens
                    SET revoked_at = now()
                    WHERE token_prefix = :prefix AND revoked_at IS NULL
                    """
                ),
                {"prefix": prefix},
            )
            revoked_count = int(result.rowcount or 0)
    finally:
        engine.dispose()

    if revoked_count == 0:
        print(f"Nenhum token ativo encontrado com prefixo {prefix}.", file=sys.stderr)
        return 1
    print(f"Tokens revogados: {revoked_count} (prefixo {prefix}).")
    return 0


def _cmd_export_tombstones(args: argparse.Namespace, database_url: str) -> int:
    from pathlib import Path

    from mcpmemory.server.backup_restore import export_lifecycle_ledger

    create_engine, _text = _load_sqlalchemy()
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            ledger = export_lifecycle_ledger(conn)
    finally:
        engine.dispose()

    rendered = json.dumps(ledger, ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(rendered + "\n", encoding="utf-8")
        print(f"Ledger exportado para {args.output}.")
    else:
        print(rendered)
    return 0


def _cmd_reapply_lifecycle(args: argparse.Namespace, database_url: str) -> int:
    from pathlib import Path

    from mcpmemory.server.backup_restore import reapply_lifecycle_ledger

    ledger = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
    if not isinstance(ledger, dict):
        msg = "Arquivo de ledger deve conter um objeto JSON."
        raise ValueError(msg)

    create_engine, _text = _load_sqlalchemy()
    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            summary = reapply_lifecycle_ledger(conn, ledger)
    finally:
        engine.dispose()

    print(json.dumps(summary))
    return 0


def _cmd_verify_purged(args: argparse.Namespace, database_url: str) -> int:
    from mcpmemory.server.backup_restore import verify_purged_derivatives

    create_engine, _text = _load_sqlalchemy()
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            report = verify_purged_derivatives(conn)
    finally:
        engine.dispose()

    has_violations = any(count > 0 for count in report.values())
    if args.as_json:
        print(json.dumps({"clean": not has_violations, "violations": report}))
    else:
        status_label = "LIMPO" if not has_violations else "VIOLAÇÕES ENCONTRADAS"
        print(f"Verificação de expurgo: {status_label} {report}")
    return 1 if has_violations else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run server administration CLI."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        database_url = _resolve_database_url(args.database_url)
        if args.command == "bootstrap-user":
            return _cmd_bootstrap_user(args, database_url)
        if args.command == "issue-token":
            return _cmd_issue_token(args, database_url)
        if args.command == "revoke-token":
            return _cmd_revoke_token(args, database_url)
        if args.command == "export-tombstones":
            return _cmd_export_tombstones(args, database_url)
        if args.command == "reapply-lifecycle":
            return _cmd_reapply_lifecycle(args, database_url)
        if args.command == "verify-purged":
            return _cmd_verify_purged(args, database_url)
        parser.print_help()
        return 2
    except (DomainError, RuntimeError, ValueError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2
