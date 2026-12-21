"""Application configuration loaded from environment variables."""

from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

POSTGRES_SCHEME_PREFIX = "postgresql+psycopg://"


class ServerSettings(BaseSettings):
    """Runtime settings for the MCPMemory API server."""

    model_config = SettingsConfigDict(env_prefix="MEM_", extra="ignore")

    database_url: SecretStr
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    environment: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: SecretStr) -> SecretStr:
        raw_url = value.get_secret_value().strip()
        if not raw_url.startswith(POSTGRES_SCHEME_PREFIX):
            msg = f"database_url must start with {POSTGRES_SCHEME_PREFIX!r}"
            raise ValueError(msg)
        if len(raw_url) <= len(POSTGRES_SCHEME_PREFIX):
            msg = "database_url must include connection target details"
            raise ValueError(msg)
        return value
