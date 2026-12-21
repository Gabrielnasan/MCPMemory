"""Integration tests for /readyz against a live PostgreSQL instance."""

import pytest
from fastapi.testclient import TestClient

from mcpmemory.config import ServerSettings
from mcpmemory.server.app import create_app
from tests.integration.conftest import DisposableDatabase

pytestmark = pytest.mark.postgres


def test_readyz_returns_200_against_postgresql_as_app_role(
    migrated_database: DisposableDatabase,
) -> None:
    settings = ServerSettings(
        database_url=migrated_database.app_url,
        environment="test",
    )
    app = create_app(settings=settings)

    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
