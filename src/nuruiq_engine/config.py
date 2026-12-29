"""Settings, read from environment variables that start with ENGINE_."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ENGINE_")

    database_url: str
    redis_url: str
    files_path: Path = Path("/var/lib/engine/files")
    # "id:secret" pairs separated by commas. Two entries allow rotation.
    ingestion_keys: SecretStr
    log_level: str = "INFO"

    # The largest file, and the largest request around it.
    max_file_bytes: int = 50 * 1024 * 1024
    max_body_bytes: int = 51 * 1024 * 1024

    # Signature age, and how long nonces are remembered. The second must cover
    # the whole window in which a timestamp is valid: past and future.
    signature_tolerance_seconds: int = 300
    nonce_ttl_seconds: int = 660

    max_attempts: int = 5
    soft_time_limit_seconds: int = 120
    hard_time_limit_seconds: int = 150
    # Per worker process. Without it, a hostile file ends the whole container.
    memory_limit_bytes: int = 256 * 1024 * 1024
    # A queued job untouched for this long has lost its message.
    stale_after_seconds: int = 600

    @field_validator("ingestion_keys")
    @classmethod
    def _keys_are_usable(cls, value: SecretStr) -> SecretStr:
        for pair in value.get_secret_value().split(","):
            key_id, _, secret = pair.strip().partition(":")
            if not key_id or len(secret) < 32:
                raise ValueError("each key needs an id and a secret of at least 32 characters")
        return value

    def key(self, key_id: str) -> bytes | None:
        for pair in self.ingestion_keys.get_secret_value().split(","):
            candidate, _, secret = pair.strip().partition(":")
            if candidate == key_id:
                return secret.encode()
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()
