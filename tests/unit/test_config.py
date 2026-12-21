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
