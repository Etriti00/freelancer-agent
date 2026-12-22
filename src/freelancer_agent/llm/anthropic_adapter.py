"""Anthropic adapter: one configured Claude model behind ``ProviderAdapter``.

Structured output goes through ``output_config.format`` with the schema passed
through the SDK's ``transform_schema`` (the API accepts a subset of JSON Schema;
unsupported constraints move into descriptions), and the service validates the
text with the full Pydantic model. The SDK's own retries are off: the service
owns retries, backoff and fallback, and records every attempt. Sampling
parameters are never sent (API version 2026-10-21 rejects them); depth is tuned
with ``effort``.

The client depends on nothing but its arguments: an explicit base URL and key,
no proxy or certificate settings from the environment, no redirects followed,
and a refusal to start
while any other ``ANTHROPIC_*`` variable is set, because the SDK reads those to
change the endpoint, add headers that replace the key, or log full prompts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import anthropic
from anthropic.types import Message, OutputConfigParam, TextBlock

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.transport import (
    checked_key,
    code_part,
    isolated_transport,
    refuse_environment,
    status_failure,
    transport_failure,
)
from freelancer_agent.llm.types import (
    MAX_TOKEN_COUNT,
    Completion,
    LLMError,
    PermanentLLMError,
    RefusalError,
    TruncatedError,
    Usage,
)

API_BASE_URL = "https://api.anthropic.com"
# The SDK ignores ANTHROPIC_API_KEY when a key is passed; every other variable in
# its namespace can change where requests go or what is logged.
ALLOWED_ENV = frozenset({"ANTHROPIC_API_KEY"})
# The only sign that a rejected request (400) was about its text; the wording is from
# platform.claude.com/docs (Mitigate jailbreaks and prompt injections). An empty credit
# balance is a 400 too, and that must not count against the project.
_FILTERED = "content filtering policy"
_TRUNCATED = frozenset({"max_tokens", "model_context_window_exceeded"})
_QUIET_LOGGERS = ("anthropic", "httpx2", "httpcore2")


def refuse_anthropic_environment(environ: dict[str, str] | None = None) -> None:
    """Fail fast if the SDK would pick up endpoint, header or logging settings."""
    refuse_environment("ANTHROPIC_", ALLOWED_ENV, environ)


class AnthropicAdapter:
    def __init__(self, config: ModelConfig, *, api_key: str, base_url: str = API_BASE_URL) -> None:
        if config.provider != "anthropic":
            raise ValueError("AnthropicAdapter needs an anthropic model config")
        refuse_anthropic_environment()
        for name in _QUIET_LOGGERS:
            # Debug logs of the SDK include full request options (prompts).
            logging.getLogger(name).setLevel(logging.WARNING)
        self._config = config
        self._client = anthropic.Anthropic(
            api_key=checked_key("anthropic_api_key", api_key),
            base_url=base_url,
            timeout=config.timeout_s,
            max_retries=0,
            # Redirects are never followed (the SDK default follows them): the
            # prompt would go to the other host and its reply pass as the model's.
            http_client=anthropic.DefaultHttpxClient(
                transport=isolated_transport(), trust_env=False, follow_redirects=False
            ),
        )

    @property
    def provider(self) -> str:
        return "anthropic"

    @property
    def model(self) -> str:
        return self._config.model

    @property
    def max_tokens(self) -> int:
        return self._config.max_tokens

    def wire_schema(self, json_schema: dict[str, Any]) -> dict[str, Any]:
        """The schema as the API accepts it: unsupported constraints move into
        descriptions (the service still validates with the full model)."""
        return anthropic.transform_schema(json_schema)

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
        outcome = _read(response)
        if isinstance(outcome, LLMError):
            raise outcome
        return outcome

    def _send(self, system: str, user: str, output_config: OutputConfigParam) -> Message | LLMError:
        """The response, or the classified failure (returned, not raised).

        Sending and decoding are separate steps, so each catch covers one side
        only: an error while building or sending the request is never mistaken
        for a bad response (and charged), and nothing raised while decoding a
        body the provider did send escapes unrecorded.
        """
        try:
            raw = self._client.messages.with_raw_response.create(
                model=self._config.model,
                max_tokens=self._config.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config=output_config,
            )
        except anthropic.APIConnectionError as exc:
            # Includes timeouts (APITimeoutError is a subclass).
            return transport_failure(
                exc.__cause__, timed_out=isinstance(exc, anthropic.APITimeoutError)
            )
        except anthropic.APIStatusError as exc:
            if exc.status_code == HTTPStatus.BAD_REQUEST and _FILTERED in exc.message:
                return RefusalError("refusal:content_filter")
            return status_failure(exc.status_code, exc.response.headers)
        try:
            return raw.parse()
        except (anthropic.APIError, ValueError, RecursionError):
            # A 200 whose body is not a valid message. Decoding is json.loads
            # on the body: besides JSON and UTF-8 errors (both ValueError) it
            # raises a plain ValueError for an oversized number and
            # RecursionError for deep nesting.
            return PermanentLLMError("bad_response", maybe_billed=True)


@dataclass(frozen=True, slots=True)
class _Reply:
    usage: Usage
    reason: object
    details: object
    blocks: list[object]


def _unpack(response: object) -> _Reply | None:
    """The fields of a well formed message, or None for anything malformed."""
    if not isinstance(response, Message):
        return None
    try:
        usage = Usage(response.usage.input_tokens, response.usage.output_tokens)
        reply = _Reply(usage, response.stop_reason, response.stop_details, list(response.content))
    except (AttributeError, TypeError):
        return None
    counts = (usage.input_tokens, usage.output_tokens)
    if not all(type(count) is int and 0 <= count <= MAX_TOKEN_COUNT for count in counts):
        return None
    return reply


def _read(response: object) -> Completion | LLMError:
    """A completion from a well formed end_turn message, else the classified failure."""
    reply = _unpack(response)
    if reply is None:
        # Possibly billed: the request reached the provider but nothing is readable.
        return PermanentLLMError("bad_response", maybe_billed=True)
    usage = reply.usage
    stopped = _stop_failure(reply.reason, reply.details, usage)
    if stopped is not None:
        return stopped
    text = next(
        (getattr(block, "text", None) for block in reply.blocks if isinstance(block, TextBlock)),
        None,
    )
    if not isinstance(text, str):
        return PermanentLLMError("no_text", usage)
    return Completion(text=text, usage=usage)


def _stop_failure(reason: object, details: object, usage: Usage) -> LLMError | None:
    """The failure a stop reason stands for, or None for a normal end_turn.

    The SDK builds messages without validating them, so the reason may hold any
    JSON type: it is used only once it is known to be a string.
    """
    if reason == "end_turn":
        return None
    if not isinstance(reason, str):
        return PermanentLLMError("stop:other", usage)
    if reason == "refusal":
        return RefusalError(_refusal_code(details), usage)
    if reason in _TRUNCATED:
        return TruncatedError(reason, usage)
    return PermanentLLMError(f"stop:{code_part(reason) or 'other'}", usage)


def _refusal_code(details: object) -> str:
    category = code_part(getattr(details, "category", None))
    return f"refusal:{category}" if category else "refusal"
