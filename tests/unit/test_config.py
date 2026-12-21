"""Unit tests for server configuration."""

import pytest
from pydantic import ValidationError

from mcpmemory.config import ServerSettings


def test_server_settings_requires_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEM_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        ServerSettings()


@pytest.mark.parametrize(
    "invalid_url",
    [
        "sqlite:///:memory:",
        "http://localhost:5432/mem",
        "postgresql://user:secret@localhost:5432/mem",
        "postgresql+psycopg://",
        "   ",
    ],
)
def test_server_settings_rejects_non_psycopg_scheme(invalid_url: str) -> None:
    with pytest.raises(ValidationError):
        ServerSettings(database_url=invalid_url)


def test_server_settings_masks_password_in_repr_and_str() -> None:
    secret_password = "super-secret-password-123"
    url = f"postgresql+psycopg://mem_app:{secret_password}@localhost:5432/mem"
    settings = ServerSettings(database_url=url, environment="test", log_level="WARNING")

    assert settings.environment == "test"
    assert settings.log_level == "WARNING"
    assert secret_password not in repr(settings)
    assert secret_password not in str(settings)
    assert settings.database_url.get_secret_value() == url


def test_server_settings_pool_defaults_and_overrides() -> None:
    url = "postgresql+psycopg://mem_app:test-pass@localhost:5432/mem"
    default_settings = ServerSettings(database_url=url)
    assert default_settings.db_pool_size == 5
    assert default_settings.db_max_overflow == 5

    custom_settings = ServerSettings(database_url=url, db_pool_size=3, db_max_overflow=2)
    assert custom_settings.db_pool_size == 3
    assert custom_settings.db_max_overflow == 2


@pytest.mark.parametrize(
    ("pool_size", "max_overflow"),
    [
        (0, 5),
        (51, 5),
        (5, -1),
        (5, 51),
    ],
)
def test_server_settings_rejects_invalid_pool_bounds(
    pool_size: int,
    max_overflow: int,
) -> None:
    url = "postgresql+psycopg://mem_app:test-pass@localhost:5432/mem"
    with pytest.raises(ValidationError):
        ServerSettings(database_url=url, db_pool_size=pool_size, db_max_overflow=max_overflow)
