"""Types shared by the provider adapters and the calling service (ADR 0003).

Errors are classified by what the service should do next, not by provider:
``TransientLLMError`` is retried on the same model; every other ``LLMError``
moves on to the fallback role at once. Error messages carry codes and status
numbers only, never prompt or response text (spec section 9).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

_CODE = re.compile(r"^[a-z0-9_.:-]{1,64}$")


class Role(StrEnum):
    TRIAGE = "triage"
    ANALYST = "analyst"
    GENERATOR = "generator"
    CRITIC = "critic"
    FALLBACK = "fallback"


class LLMError(Exception):
    """A call failed; ``code`` is a short machine readable reason.

    ``usage`` is set when the provider answered (a refusal or a truncated reply
    still costs tokens, which count against the daily cap).
    """

    def __init__(self, code: str, usage: Usage | None = None) -> None:
        if not _CODE.fullmatch(code):
            raise ValueError("an LLM error code must be a short code")
        super().__init__(code)
        self.code = code
        self.usage = usage


class TransientLLMError(LLMError):
    """Rate limit, overload, server error, timeout or connection failure: retry."""


class PermanentLLMError(LLMError):
    """The request itself was rejected (bad request, auth, unknown model)."""


class RefusalError(LLMError):
    """The model declined; retrying the same model is pointless."""


class TruncatedError(LLMError):
    """The output hit max_tokens before the JSON was complete."""


class SchemaError(LLMError):
    """The output did not validate against the schema, even after one correction."""


class BudgetExceededError(LLMError):
    """Today's LLM spend reached the configured cap; no further calls are made."""


class LLMUnavailableError(LLMError):
    """Every attempt on the role and its fallback failed."""


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class Completion:
    """What an adapter returns: the raw text of one successful response."""

    text: str
    usage: Usage
    model: str


class ProviderAdapter(Protocol):
    """One configured model of one provider. Adapters never retry."""

    @property
    def provider(self) -> str: ...

    @property
    def model(self) -> str: ...

    def complete(self, *, system: str, user: str, json_schema: dict[str, Any]) -> Completion:
        """Raise an ``LLMError`` subclass on failure, never a provider exception."""
        ...


@dataclass(frozen=True, slots=True)
class LLMResult[T]:
    value: T
    role: Role
    provider: str
    model: str
    attempts: int
    cost_usd_micros: int


@dataclass(frozen=True, slots=True)
class LlmCallRecord:
    """One attempt, as an ``llm_calls`` row: metadata only, never bodies."""

    trace_id: str
    draft_id: str | None
    project_id: int | None
    role: Role
    provider: str
    model: str
    prompt_version: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    cost_usd_micros: int
    outcome: str
    error: str | None

    def __post_init__(self) -> None:
        for name, value in (("outcome", self.outcome), ("error", self.error)):
            if value is not None and not _CODE.fullmatch(value):
                raise ValueError(f"{name} must be a short code, not free text")


class CallRecorder(Protocol):
    """Where attempts are written and today's spend is read (the repository)."""

    def record_llm_call(self, call: LlmCallRecord) -> None: ...

    def llm_cost_since(self, since: datetime) -> int: ...
