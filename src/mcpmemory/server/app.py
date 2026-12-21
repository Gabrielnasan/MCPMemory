"""FastAPI application factory with probes and versioned API routes."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError

from mcpmemory import __version__
from mcpmemory.config import ServerSettings
from mcpmemory.domain.errors import (
    AuthenticationError,
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    ValidationDomainError,
)
from mcpmemory.server.db import create_db_engine
from mcpmemory.server.routes.v1 import router as v1_router

logger = logging.getLogger(__name__)


def _domain_error_status_code(exc: DomainError) -> int:
    if isinstance(exc, AuthenticationError):
        return status.HTTP_401_UNAUTHORIZED
    if isinstance(exc, PermissionDeniedError):
        return status.HTTP_403_FORBIDDEN
    if isinstance(exc, NotFoundError):
        return status.HTTP_404_NOT_FOUND
    if isinstance(exc, ConflictError):
        return status.HTTP_409_CONFLICT
    if isinstance(exc, ValidationDomainError):
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_400_BAD_REQUEST


def create_app(
    settings: ServerSettings | None = None,
    engine: Engine | None = None,
) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_engine = engine
    resolved_settings = settings

    if resolved_engine is None:
        if resolved_settings is None:
            resolved_settings = ServerSettings()
        resolved_engine = create_db_engine(
            resolved_settings.database_url.get_secret_value(),
            pool_size=resolved_settings.db_pool_size,
            max_overflow=resolved_settings.db_max_overflow,
        )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            application.state.engine.dispose()

    app = FastAPI(
        title="MCPMemory API",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.engine = resolved_engine

    @app.exception_handler(DomainError)
    async def handle_domain_error(_request: Request, exc: DomainError) -> JSONResponse:
        headers = (
            {"WWW-Authenticate": "Bearer"} if isinstance(exc, AuthenticationError) else None
        )
        return JSONResponse(
            status_code=_domain_error_status_code(exc),
            content={"error": {"code": exc.code, "message": exc.message}},
            headers=headers,
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(request: Request) -> JSONResponse:
        db_engine: Engine = request.app.state.engine
        try:
            with db_engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            logger.warning("database readiness check failed: %s", type(exc).__name__)
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(status_code=200, content={"status": "ok"})

    app.include_router(v1_router)
    return app
