"""Gemini adapter: one configured Gemini model behind ``ProviderAdapter``.

It calls the documented REST method ``models.generateContent`` directly over
httpx2 instead of through the ``google-genai`` SDK (ADR 0003, amended): that SDK
reads environment variables that switch the endpoint, the backend (Vertex), the
HTTP library and the CA bundle, follows redirects, and parses the reply inside
the same call that sends it. One POST with an explicit URL, key header and
isolated transport has none of that, and the reply is validated here with
Pydantic like any other external input.

Structured output uses ``responseJsonSchema`` (the model ignores keywords it does
not support; the service validates with the full Pydantic model). Depth is tuned
with ``thinkingConfig.thinkingLevel``; sampling parameters are not sent (Gemini
3.6 and newer ignore them). ``store`` is off. Thinking tokens are billed as
output, so they count as output tokens here.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Self

import httpx2
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    model_validator,
)

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.transport import (
    checked_key,
    code_part,
    isolated_transport,
    status_failure,
    transport_failure,
)
from freelancer_agent.llm.types import (
    MAX_TOKEN_COUNT,
    Completion,
    LLMError,
    PermanentLLMError,
    RefusalError,
    TransientLLMError,
    TruncatedError,
    Usage,
)

API_BASE_URL = "https://generativelanguage.googleapis.com"
API_VERSION = "v1beta"
# A reply is at most max_tokens of text plus metadata and thought signatures;
# anything larger is not a reply this adapter asked for.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Finish reasons meaning the model or a filter declined to answer.
_REFUSED = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "LANGUAGE"}
)
_QUIET_LOGGERS = ("httpx2", "httpcore2")


class _Wire(BaseModel):
    # Unknown fields are ignored (the API adds fields); known ones are typed strictly.
    model_config = ConfigDict(extra="ignore", strict=True, populate_by_name=True)


class _Part(_Wire):
    text: StrictStr | None = None
    thought: StrictBool | None = None


class _Content(_Wire):
    parts: list[_Part] = Field(default_factory=list[_Part])


class _Candidate(_Wire):
    content: _Content | None = None
    finish_reason: StrictStr | None = Field(default=None, alias="finishReason")


class _PromptFeedback(_Wire):
    block_reason: StrictStr | None = Field(default=None, alias="blockReason")


class _UsageMetadata(_Wire):
    prompt: int = Field(ge=0, le=MAX_TOKEN_COUNT, alias="promptTokenCount")
    candidates: int = Field(default=0, ge=0, le=MAX_TOKEN_COUNT, alias="candidatesTokenCount")
    thoughts: int = Field(default=0, ge=0, le=MAX_TOKEN_COUNT, alias="thoughtsTokenCount")

    @property
    def output(self) -> int:
        """Billed output: the reply plus thinking, which is priced as output."""
        return self.candidates + self.thoughts

    @model_validator(mode="after")
    def _storable(self) -> Self:
        # The call log stores output as one integer, so the sum must fit too.
        if self.output > MAX_TOKEN_COUNT:
            raise ValueError("the output token count is too large to record")
        return self


class _Reply(_Wire):
    candidates: list[_Candidate] = Field(default_factory=list[_Candidate])
    prompt_feedback: _PromptFeedback | None = Field(default=None, alias="promptFeedback")
    usage: _UsageMetadata = Field(alias="usageMetadata")


class GeminiAdapter:
    def __init__(
        self,
        config: ModelConfig,
        *,
        api_key: str,
        base_url: str = API_BASE_URL,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if config.provider != "gemini":
            raise ValueError("GeminiAdapter needs a gemini model config")
        for name in _QUIET_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)
        self._config = config
        self._monotonic = monotonic
        # The model id is a URL path segment; config validation keeps it to
        # letters, digits, dots, dashes and underscores.
        self._path = f"/{API_VERSION}/models/{config.model}:generateContent"
        self._client = httpx2.Client(
            base_url=base_url,
            headers={"x-goog-api-key": checked_key("gemini_api_key", api_key)},
            timeout=config.timeout_s,
            follow_redirects=False,
            transport=isolated_transport(),
            trust_env=False,
        )

    @property
    def provider(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return self._config.model

    @property
    def max_tokens(self) -> int:
        return self._config.max_tokens

    def wire_schema(self, json_schema: dict[str, Any]) -> dict[str, Any]:
        """Sent as is: the API ignores keywords it does not support."""
        return json_schema

    def complete(self, *, system: str, user: str, json_schema: dict[str, Any]) -> Completion:
        generation: dict[str, Any] = {
            "responseMimeType": "application/json",
            "responseJsonSchema": json_schema,
            "maxOutputTokens": self._config.max_tokens,
        }
        if self._config.effort is not None:
            generation["thinkingConfig"] = {"thinkingLevel": self._config.effort.upper()}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": generation,
            "store": False,
        }
        raw = self._send(body)
        if isinstance(raw, LLMError):
            # Raised here, outside any except clause, so no transport error is chained.
            raise raw
        outcome = _read(raw)
        if isinstance(outcome, LLMError):
            raise outcome
        return outcome

    def _send(self, body: dict[str, Any]) -> bytes | LLMError:
        """The body of a 200 reply, or the classified failure (returned, not raised).

        An error status is classified from its code and headers alone; its body
        is never read. A 200 body is read up to ``MAX_RESPONSE_BYTES`` and within
        ``timeout_s`` of the start overall, since the client's timeout applies
        to each read separately.
        """
        deadline = self._monotonic() + self._config.timeout_s
        try:
            with self._client.stream("POST", self._path, json=body) as response:
                if response.status_code != 200:
                    return status_failure(response.status_code, response.headers)
                return self._read_body(response, deadline)
        except httpx2.TimeoutException as exc:
            return transport_failure(exc, timed_out=True)
        except httpx2.TransportError as exc:
            return transport_failure(exc, timed_out=False)

    def _read_body(self, response: httpx2.Response, deadline: float) -> bytes | LLMError:
        chunks: list[bytes] = []
        size = 0
        try:
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE_BYTES:
                    return PermanentLLMError("bad_response", maybe_billed=True)
                if self._monotonic() > deadline:
                    return TransientLLMError("timeout", maybe_billed=True)
                chunks.append(chunk)
        except httpx2.DecodingError:
            # A body whose content encoding does not decode.
            return PermanentLLMError("bad_response", maybe_billed=True)
        return b"".join(chunks)


def _read(raw: bytes) -> Completion | LLMError:
    """A completion from a well formed reply, else the classified failure."""
    try:
        reply = _Reply.model_validate_json(raw)
    except ValidationError:
        # Not UTF-8 JSON, nested beyond the parser's limit, or not shaped like
        # a reply: Pydantic's own JSON parser reports all of these this way.
        return PermanentLLMError("bad_response", maybe_billed=True)
    usage = Usage(reply.usage.prompt, reply.usage.output)
    blocked = reply.prompt_feedback.block_reason if reply.prompt_feedback else None
    if blocked is not None:
        return RefusalError(_code("refusal", blocked), usage)
    if not reply.candidates:
        return PermanentLLMError("no_text", usage)
    return _answer(reply.candidates[0], usage)


def _answer(candidate: _Candidate, usage: Usage) -> Completion | LLMError:
    """The text of the first candidate, unless it stopped early or holds none."""
    stopped = _stop_failure(candidate.finish_reason, usage)
    if stopped is not None:
        return stopped
    parts = candidate.content.parts if candidate.content else []
    text = "".join(part.text for part in parts if part.text is not None and not part.thought)
    if not text:
        return PermanentLLMError("no_text", usage)
    return Completion(text=text, usage=usage)


def _stop_failure(reason: str | None, usage: Usage) -> LLMError | None:
    if reason == "STOP":
        return None
    if reason == "MAX_TOKENS":
        return TruncatedError("max_tokens", usage)
    if reason in _REFUSED:
        return RefusalError(_code("refusal", reason), usage)
    return PermanentLLMError(_code("stop", reason), usage)


def _code(kind: str, reason: str | None) -> str:
    part = code_part(reason.lower()) if reason is not None else None
    return f"{kind}:{part or 'other'}"
