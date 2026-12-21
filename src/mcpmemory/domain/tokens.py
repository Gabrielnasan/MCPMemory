"""Generation and SHA-256 hashing helpers for opaque personal access tokens."""

import hashlib
import secrets
from dataclasses import dataclass

from mcpmemory.domain.errors import AuthenticationError

TOKEN_PREFIX = "mem_pat_"  # noqa: S105 - public format prefix, not a secret
TOKEN_PREFIX_LENGTH = 16
TOKEN_BYTES = 32
MIN_TOKEN_LENGTH = 32


@dataclass(frozen=True)
class GeneratedToken:
    """Newly generated personal access token with masked representation."""

    plaintext: str
    token_prefix: str
    token_hash: str

    def __repr__(self) -> str:
        return f"GeneratedToken(token_prefix={self.token_prefix!r}, token_hash={self.token_hash!r})"


def generate_personal_access_token() -> GeneratedToken:
    """Generate a cryptographically random opaque token and its SHA-256 digest."""
    plaintext = f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"
    token_prefix = plaintext[:TOKEN_PREFIX_LENGTH]
    token_hash = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
    return GeneratedToken(
        plaintext=plaintext,
        token_prefix=token_prefix,
        token_hash=token_hash,
    )


def hash_personal_access_token(raw_token: str) -> str:
    """Validate token format and return its SHA-256 hex digest without leaking input."""
    stripped = raw_token.strip()
    if not stripped.startswith(TOKEN_PREFIX) or len(stripped) < MIN_TOKEN_LENGTH:
        raise AuthenticationError("invalid_token", "Invalid personal access token.")
    return hashlib.sha256(stripped.encode("utf-8")).hexdigest()
