"""The language model, which runs beside the engine and has no way out of its network."""

import time
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from nuruiq_engine.config import Settings


class ModelUnavailable(Exception):
    """There is no model, or it does not reply in time."""


class InvalidReply(Exception):
    """It replied with something that must not be used."""


class PromptTooLong(Exception):
    """It was not read, and not answered."""


@dataclass(frozen=True)
class Reply:
    content: str
    prompt_tokens: int
    reply_tokens: int
    seconds: float


class _Message(BaseModel):
    content: str


class _Given(BaseModel):
    message: _Message
    done_reason: str
    prompt_eval_count: int = Field(ge=0)
    eval_count: int = Field(ge=0)
    # In nanoseconds.
    total_duration: int = Field(ge=0, lt=2**63)


class LanguageModel:
    """Ollama. Another one needs the same method."""

    def __init__(self, settings: Settings) -> None:
        if settings.model_url is None:
            raise ModelUnavailable("ENGINE_MODEL_URL is not set.")
        self._settings = settings
        # Never through a proxy of the environment: it would see the documents.
        self._http = httpx.Client(base_url=settings.model_url, trust_env=False)

    def __enter__(self) -> "LanguageModel":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def reply(
        self, instructions: str, prompt: str, schema: dict[str, Any], deadline: float
    ) -> Reply:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ModelUnavailable("No time is left.")
        settings = self._settings
        request = {
            "model": settings.model_name,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "think": False,
            "format": schema,
            "options": {
                # The same question gets the same answer.
                "temperature": 0,
                "seed": 1,
                "num_ctx": settings.model_context_tokens,
                "num_predict": settings.model_reply_tokens,
            },
        }
        try:
            response = self._http.post("/api/chat", json=request, timeout=left)
            if response.status_code == 400 and "exceeds the available context" in response.text:
                raise PromptTooLong
            response.raise_for_status()
            given = _Given.model_validate_json(response.content)
        except httpx.HTTPStatusError as error:
            raise ModelUnavailable(f"The model answered {error.response.status_code}.") from error
        except (httpx.HTTPError, ValidationError) as error:
            raise ModelUnavailable(type(error).__name__) from error
        if given.done_reason != "stop":
            raise InvalidReply("cut_off")
        return Reply(
            content=given.message.content,
            prompt_tokens=given.prompt_eval_count,
            reply_tokens=given.eval_count,
            seconds=given.total_duration / 1e9,
        )
