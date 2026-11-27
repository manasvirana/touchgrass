"""Settings for the orders service, read from environment variables."""

from functools import lru_cache
from typing import Literal

from pydantic import AnyHttpUrl, Field, RedisDsn, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration for the service.

    Each field is read from the environment variable with the same name,
    ignoring case: `db_pool_size` comes from `DB_POOL_SIZE`. A field without
    a default is required, so a missing value stops the app at startup.
    """

    model_config = SettingsConfigDict(
        frozen=True,
        # Keeps passwords and keys out of validation error messages.
        hide_input_in_errors=True,
    )

    # Identity
    service_name: str = "orders"
    app_version: str = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Postgres
    database_url: SecretStr
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_pool_timeout_seconds: float = Field(default=3.0, gt=0)
    db_query_timeout_seconds: float = Field(default=3.0, gt=0)

    # Redis
    redis_url: RedisDsn
    redis_timeout_seconds: float = Field(default=0.5, gt=0)
    inventory_cache_ttl_seconds: int = Field(default=30, ge=1)

    # Payment provider
    payment_url: AnyHttpUrl
    payment_api_key: SecretStr = Field(min_length=1)
    payment_timeout_seconds: float = Field(default=2.0, gt=0)

    @field_validator("database_url")
    @classmethod
    def require_async_driver(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with postgresql+asyncpg://")
        return value


@lru_cache
def get_settings() -> Settings:
    """Load the settings once and reuse them."""
    return Settings()
