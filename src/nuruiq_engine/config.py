"""Settings, read from environment variables that start with ENGINE_."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ENGINE_")

    database_url: str
    redis_url: str
    files_path: Path = Path("/var/lib/engine/files")
    # "id:secret" pairs separated by commas. Two entries allow rotation.
    ingestion_keys: SecretStr
    # In the same form. They can search and nothing else.
    portal_keys: SecretStr = SecretStr("")
    # In the same form. With one of them, the CMS signs who a reader of the portal is.
    reader_keys: SecretStr = SecretStr("")
    # Without it there is no search. Changes are kept until there is one.
    search_url: str | None = None
    # Ollama. Without it there are no answers to questions.
    model_url: str | None = None
    model_name: str = "granite4.2:3b"
    # What it reads and writes together, and what it may write at most. With more, a model of this
    # size does not fit into 4 GB of a graphics card any more, and gets ten times slower.
    model_context_tokens: int = 4_096
    model_reply_tokens: int = 400
    model_timeout_seconds: int = 90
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

    @field_validator("search_url", "model_url")
    @classmethod
    def _empty_is_none(cls, value: str | None) -> str | None:
        # Compose can only set a variable to nothing.
        return value or None

    @field_validator("ingestion_keys", "portal_keys", "reader_keys")
    @classmethod
    def _keys_are_usable(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        if info.field_name != "ingestion_keys" and not value.get_secret_value():
            return value
        for pair in value.get_secret_value().split(","):
            key_id, _, secret = pair.strip().partition(":")
            if not key_id or len(secret) < 32:
                raise ValueError("each key needs an id and a secret of at least 32 characters")
        return value

    def key(self, key_id: str, *, portal: bool = False) -> bytes | None:
        keys = self.portal_keys if portal else self.ingestion_keys
        for pair in keys.get_secret_value().split(","):
            candidate, _, secret = pair.strip().partition(":")
            # Without any keys there is one empty pair, which must open nothing.
            if secret and candidate == key_id:
                return secret.encode()
        return None

    def reader_secrets(self) -> list[bytes]:
        pairs = self.reader_keys.get_secret_value().split(",")
        # Without any keys there is one empty pair, which must open nothing.
        return [secret.encode() for pair in pairs if (secret := pair.strip().partition(":")[2])]


@lru_cache
def get_settings() -> Settings:
    return Settings()
