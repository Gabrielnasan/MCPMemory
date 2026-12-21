"""Unit tests for /healthz and /readyz endpoints."""

import logging
from typing import NoReturn

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from mcpmemory.config import ServerSettings
from mcpmemory.server.app import create_app


class _FailingEngine:
    """Minimal Engine double that always fails on connect()."""

    def __init__(self) -> None:
        self.disposed = False

    def connect(self) -> NoReturn:
        raise OperationalError("SELECT 1", {}, RuntimeError("connection refused"))

    def dispose(self) -> None:
        self.disposed = True


def test_healthz_succeeds_without_touching_database() -> None:
    failing_engine = _FailingEngine()
    app = create_app(engine=failing_engine)  # type: ignore[arg-type]

    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert failing_engine.disposed is True


def test_readyz_returns_503_and_logs_without_sensitive_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failing_engine = _FailingEngine()
    app = create_app(engine=failing_engine)  # type: ignore[arg-type]

    with (
        caplog.at_level(logging.WARNING, logger="mcpmemory.server.app"),
        TestClient(app) as client,
    ):
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert any("OperationalError" in record.message for record in caplog.records)
    assert all("connection refused" not in record.message for record in caplog.records)


def test_readyz_returns_200_with_working_engine() -> None:
    memory_engine = create_engine("sqlite:///:memory:")
    app = create_app(engine=memory_engine)

    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_create_app_uses_settings_when_engine_not_provided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MEM_DATABASE_URL",
        "postgresql+psycopg://mem_app:test-pass@localhost:5432/mem",
    )
    app = create_app()
    assert isinstance(app.state.settings, ServerSettings)
    assert app.state.engine is not None
    app.state.engine.dispose()
