"""The language model, which runs beside the engine and has no way out of its network."""

import json
from dataclasses import dataclass
from typing import Any

import httpx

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


class LanguageModel:
    """Ollama. Another one needs the same method."""

    def __init__(self, settings: Settings) -> None:
        if settings.model_url is None:
            raise ModelUnavailable("ENGINE_MODEL_URL is not set.")
        self._settings = settings
        # Never through a proxy of the environment: it would see the documents.
        self._http = httpx.Client(
            base_url=settings.model_url, timeout=settings.model_timeout_seconds, trust_env=False
        )

    def __enter__(self) -> "LanguageModel":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def reply(self, instructions: str, prompt: str, schema: dict[str, Any]) -> Reply:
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
            response = self._http.post("/api/chat", json=request)
            if response.status_code == 400 and "exceeds the available context" in response.text:
                raise PromptTooLong
            response.raise_for_status()
            given = response.json()
            reply = Reply(
                content=given["message"]["content"],
                prompt_tokens=int(given["prompt_eval_count"]),
                reply_tokens=int(given["eval_count"]),
                seconds=given["total_duration"] / 1e9,
            )
            ended = given["done_reason"]
        except httpx.HTTPStatusError as error:
            raise ModelUnavailable(f"The model answered {error.response.status_code}.") from error
        except (httpx.HTTPError, json.JSONDecodeError, KeyError, TypeError) as error:
            raise ModelUnavailable(type(error).__name__) from error
        if ended != "stop":
            raise InvalidReply("cut_off")
        return reply
