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
from typing import Any, Literal, Protocol, get_args

_CODE = re.compile(r"^[a-z0-9_.:-]{1,64}$")

# The llm_calls token columns are PostgreSQL integers; a reply reporting more
# cannot be recorded, so adapters treat it as unreadable.
MAX_TOKEN_COUNT = 2**31 - 1

# What one attempt came to, as stored in llm_calls.outcome.
Outcome = Literal["ok", "schema_invalid", "transient", "refusal", "truncated", "permanent"]
OUTCOMES: frozenset[str] = frozenset(get_args(Outcome))


class Role(StrEnum):
    TRIAGE = "triage"
    ANALYST = "analyst"
    GENERATOR = "generator"
    CRITIC = "critic"
    FALLBACK = "fallback"


class LLMError(Exception):
    """A call failed; ``code`` is a short machine readable reason.

    ``usage`` is set when the provider answered (a refusal or a truncated reply
    still costs tokens, which count against the daily cap). ``maybe_billed``
    marks a failure after the request may have reached the provider with no
    usage returned (a timeout, a dropped connection, an unreadable response):
    the service charges a worst case estimate so the cap cannot be bypassed.
    """

    def __init__(
        self, code: str, usage: Usage | None = None, *, maybe_billed: bool = False
    ) -> None:
        if not _CODE.fullmatch(code):
            raise ValueError("an LLM error code must be a short code")
        super().__init__(code)
        self.code = code
        self.usage = usage
        self.maybe_billed = maybe_billed


class TransientLLMError(LLMError):
    """Rate limit, overload, server error, timeout or connection failure: retry.

    ``retry_after_s`` is the provider's requested wait, if it sent one.
    """

    def __init__(
        self, code: str, *, retry_after_s: float | None = None, maybe_billed: bool = False
    ) -> None:
        super().__init__(code, maybe_billed=maybe_billed)
        self.retry_after_s = retry_after_s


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


class AllowanceUsedUpError(LLMError):
    """A part of the run used up the money or the time set aside for it."""

    # A model had already replied to this request, but gave nothing usable.
    answered: bool = False


class LLMUnavailableError(LLMError):
    """Every attempt on the role and its fallback failed."""

    def __init__(
        self, code: str, role: Role, *, answered: bool = False, refused: bool = False
    ) -> None:
        super().__init__(code)
        self.role = role
        # A model did reply, but refused or gave nothing usable: the provider is up.
        self.answered = answered
        # A model declined the content. Other useless answers can also be our fault,
        # for example an output limit that is too low.
        self.refused = refused


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class Completion:
    """What an adapter returns: the raw text of one successful response."""

    text: str
    usage: Usage


class ProviderAdapter(Protocol):
    """One configured model of one provider. Adapters never retry."""

    @property
    def provider(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def max_tokens(self) -> int:
        """The output cap of one request: the worst case a lost reply can cost."""
        ...

    def wire_schema(self, json_schema: dict[str, Any]) -> dict[str, Any]:
        """The schema in the form this provider's structured output accepts."""
        ...

    def complete(self, *, system: str, user: str, json_schema: dict[str, Any]) -> Completion:
        """Send ``json_schema`` (already from ``wire_schema``) as the output format.

        Raise an ``LLMError`` subclass on failure, never a provider exception.
        """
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
    outcome: Outcome
    error: str | None

    def __post_init__(self) -> None:
        if self.outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {self.outcome!r}")
        if self.error is not None and not _CODE.fullmatch(self.error):
            raise ValueError("error must be a short code, not free text")


class CallRecorder(Protocol):
    """Where attempts are written and today's spend is read (the repository)."""

    def record_llm_call(self, call: LlmCallRecord) -> None: ...

    def llm_cost_since(self, since: datetime) -> int: ...
