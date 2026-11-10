"""Anthropic adapter: one configured Claude model behind ``ProviderAdapter``.

Structured output goes through ``output_config.format`` (a JSON schema); the
service validates the text with the same Pydantic model for every provider.
The SDK's own retries are off (``max_retries=0``): the service owns retries,
backoff and fallback, and records every attempt. Sampling parameters are never
sent (API version 2026-10-21 rejects them); depth is tuned with ``effort``.
"""

from __future__ import annotations

import re
from typing import Any

import anthropic
from anthropic.types import Message, OutputConfigParam, TextBlock

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.types import (
    Completion,
    LLMError,
    PermanentLLMError,
    RefusalError,
    TransientLLMError,
    TruncatedError,
    Usage,
)

_RETRYABLE_STATUS = frozenset({408, 409, 429})
_CATEGORY = re.compile(r"^[a-z0-9_]{1,32}$")


class AnthropicAdapter:
    def __init__(self, config: ModelConfig, *, api_key: str, base_url: str | None = None) -> None:
        if config.provider != "anthropic":
            raise ValueError("AnthropicAdapter needs an anthropic model config")
        self._config = config
        self._client = anthropic.Anthropic(
            api_key=api_key, base_url=base_url, timeout=config.timeout_s, max_retries=0
        )

    @property
    def provider(self) -> str:
        return "anthropic"

    @property
    def model(self) -> str:
        return self._config.model

    def complete(self, *, system: str, user: str, json_schema: dict[str, Any]) -> Completion:
        output_config: OutputConfigParam = {
            "format": {"type": "json_schema", "schema": json_schema}
        }
        if self._config.effort is not None:
            output_config["effort"] = self._config.effort
        response = self._send(system, user, output_config)
        if isinstance(response, LLMError):
            # Raised here, outside any except clause, so no provider error is chained.
            raise response
        usage = Usage(response.usage.input_tokens, response.usage.output_tokens)
        if response.stop_reason == "refusal":
            raise RefusalError(_refusal_code(response.stop_details), usage)
        if response.stop_reason == "max_tokens":
            raise TruncatedError("max_tokens", usage)
        text = next(
            (block.text for block in response.content if isinstance(block, TextBlock)), None
        )
        if text is None:
            raise PermanentLLMError("no_text", usage)
        return Completion(text=text, usage=usage, model=response.model)

    def _send(self, system: str, user: str, output_config: OutputConfigParam) -> Message | LLMError:
        """The response, or the classified failure (returned, not raised)."""
        try:
            return self._client.messages.create(
                model=self._config.model,
                max_tokens=self._config.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config=output_config,
            )
        except anthropic.APITimeoutError:
            return TransientLLMError("timeout")
        except anthropic.APIConnectionError:
            return TransientLLMError("connection")
        except anthropic.APIStatusError as exc:
            status = exc.status_code
            retryable = status in _RETRYABLE_STATUS or status >= 500
            return (TransientLLMError if retryable else PermanentLLMError)(f"http_{status}")


def _refusal_code(details: object) -> str:
    category = getattr(details, "category", None)
    if isinstance(category, str) and _CATEGORY.fullmatch(category):
        return f"refusal:{category}"
    return "refusal"
