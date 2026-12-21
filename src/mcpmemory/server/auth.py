"""Bearer personal access token authentication dependency for FastAPI."""

from uuid import UUID

from fastapi import Request
from sqlalchemy import Engine, text

from mcpmemory.domain.errors import AuthenticationError
from mcpmemory.domain.models import AuthenticatedPrincipal
from mcpmemory.domain.tokens import hash_personal_access_token


def _extract_bearer_token(authorization_header: str | None) -> str:
    if authorization_header is None:
        raise AuthenticationError("missing_token", "Authorization header is required.")
    scheme, _, token = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError("invalid_token", "Authorization header must use Bearer scheme.")
    return token.strip()


def get_current_principal(request: Request) -> AuthenticatedPrincipal:
    """Authenticate caller from Bearer token without ever logging or returning the secret."""
    raw_token = _extract_bearer_token(request.headers.get("Authorization"))
    token_hash = hash_personal_access_token(raw_token)
    engine: Engine = request.app.state.engine

    with engine.begin() as connection:
        row = connection.execute(
            text(
                """
                SELECT token_id, user_id, username, display_name
                FROM app_authenticate_token(:token_hash)
                """
            ),
            {"token_hash": token_hash},
        ).fetchone()

    if row is None:
        raise AuthenticationError("invalid_token", "Invalid, expired or revoked access token.")

    return AuthenticatedPrincipal(
        token_id=UUID(str(row[0])),
        user_id=UUID(str(row[1])),
        username=str(row[2]),
        display_name=str(row[3]),
    )
