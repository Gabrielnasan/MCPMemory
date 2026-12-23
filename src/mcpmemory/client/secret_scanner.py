"""Local regex-based scanner warning about potential credentials before sharing."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SecretFinding:
    """Metadata describing a potential credential leak without echoing its value."""

    rule_id: str
    field: str
    description: str


DETECTION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "mcpmemory_pat",
        re.compile(r"\bmem_pat_[A-Za-z0-9_-]{12,}"),
        "Possível token pessoal do MCPMemory detectado.",
    ),
    (
        "github_token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        "Possível token do GitHub detectado.",
    ),
    (
        "api_secret_key",
        re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b"),
        "Possível chave de API ou credencial cloud detectada.",
    ),
    (
        "private_key_pem",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Possível chave privada PEM detectada.",
    ),
    (
        "connection_uri_credentials",
        re.compile(
            r"\b(?:postgresql(?:\+psycopg)?|postgres|mysql|mariadb|mongodb(?:\+srv)?|"
            r"redis|rediss|amqp)://[^/\s:@]+:[^/\s@]+@"
        ),
        "Possível URI de conexão contendo usuário e senha detectada.",
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|senha|secret|api[_-]?key|access[_-]?token|"
            r"auth[_-]?token|client[_-]?secret)\s*[:=]\s*['\"]?[^\s'\"]{8,}"
        ),
        "Possível atribuição de senha, segredo ou token detectada.",
    ),
    (
        "bearer_header",
        re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
        "Possível cabeçalho Authorization Bearer detectado.",
    ),
)


def scan_memory_for_secrets(*, title: str, body: str) -> tuple[SecretFinding, ...]:
    """Scan title and body for credential-like patterns without returning matched text."""
    findings: list[SecretFinding] = []
    for field_name, content in (("title", title), ("body", body)):
        for rule_id, pattern, description in DETECTION_RULES:
            if pattern.search(content):
                findings.append(
                    SecretFinding(
                        rule_id=rule_id,
                        field=field_name,
                        description=description,
                    )
                )
    return tuple(findings)
