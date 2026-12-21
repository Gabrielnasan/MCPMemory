"""Local credential storage and server URL validation for the `mem` CLI."""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from mcpmemory.domain.errors import AuthenticationError, ValidationDomainError

CONFIG_DIR_ENV = "MEM_CONFIG_DIR"
CREDENTIALS_FILENAME = "credentials.json"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True)
class StoredCredentials:
    """Client credentials persisted locally outside project repositories."""

    server_url: str
    token: str
    username: str
    ca_cert: str | None = None

    def __repr__(self) -> str:
        return (
            f"StoredCredentials(server_url={self.server_url!r}, "
            f"username={self.username!r}, ca_cert={self.ca_cert!r})"
        )


def resolve_config_dir() -> Path:
    """Return the user-scoped MCPMemory configuration directory."""
    explicit = os.environ.get(CONFIG_DIR_ENV, "").strip()
    if explicit:
        return Path(explicit).expanduser()

    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            return Path(appdata) / "mcpmemory"

    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config:
        return Path(xdg_config) / "mcpmemory"
    return Path.home() / ".config" / "mcpmemory"


def credentials_path(config_dir: Path | None = None) -> Path:
    """Return the full path to the local credentials file."""
    return (config_dir or resolve_config_dir()) / CREDENTIALS_FILENAME


def validate_server_url(server_url: str, *, allow_insecure_http: bool = False) -> str:
    """Normalize and validate server URL, requiring HTTPS except explicit local dev."""
    normalized = server_url.strip().rstrip("/")
    parsed = urlparse(normalized)
    if not parsed.scheme or not parsed.netloc:
        raise ValidationDomainError(
            "invalid_server_url",
            "URL do servidor inválida. Informe um endereço completo "
            "(ex.: https://memoria.exemplo.com).",
        )
    if parsed.username or parsed.password:
        raise ValidationDomainError(
            "invalid_server_url",
            "Não inclua credenciais na URL do servidor.",
        )
    if parsed.scheme == "https":
        return normalized
    if parsed.scheme == "http" and allow_insecure_http and parsed.hostname in LOOPBACK_HOSTS:
        return normalized
    raise ValidationDomainError(
        "insecure_server_url",
        "A comunicação exige HTTPS. Use --allow-insecure-http apenas para localhost em testes.",
    )


def save_credentials(
    credentials: StoredCredentials,
    *,
    config_dir: Path | None = None,
) -> Path:
    """Atomically write local credentials with owner-only permissions when supported."""
    target_dir = config_dir or resolve_config_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = target_dir / CREDENTIALS_FILENAME
    tmp_path = target_dir / f".{CREDENTIALS_FILENAME}.tmp.{os.getpid()}"

    payload = {
        "server_url": credentials.server_url,
        "token": credentials.token,
        "username": credentials.username,
        "ca_cert": credentials.ca_cert,
    }
    encoded = json.dumps(payload, indent=2) + "\n"
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    return target_path


def load_credentials(*, config_dir: Path | None = None) -> StoredCredentials:
    """Load stored credentials or raise AuthenticationError if not logged in."""
    target_path = credentials_path(config_dir)
    if not target_path.exists():
        raise AuthenticationError(
            "not_logged_in",
            "Nenhuma credencial encontrada. Execute `mem login --server <url>` em um terminal.",
        )
    try:
        data = json.loads(target_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuthenticationError(
            "invalid_credentials_file",
            "Arquivo de credenciais local inválido. Execute `mem login` novamente.",
        ) from exc

    if not isinstance(data, dict):
        raise AuthenticationError(
            "invalid_credentials_file",
            "Arquivo de credenciais local inválido. Execute `mem login` novamente.",
        )

    server_url = data.get("server_url")
    token = data.get("token")
    username = data.get("username")
    ca_cert = data.get("ca_cert")
    if not all(isinstance(v, str) and v for v in (server_url, token, username)):
        raise AuthenticationError(
            "invalid_credentials_file",
            "Arquivo de credenciais incompleto. Execute `mem login` novamente.",
        )
    return StoredCredentials(
        server_url=str(server_url),
        token=str(token),
        username=str(username),
        ca_cert=str(ca_cert) if isinstance(ca_cert, str) and ca_cert else None,
    )
