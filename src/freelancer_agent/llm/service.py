"""Calling a role: budget, retries, schema correction, fallback, call log (ADR 0003).

For each attempt the daily spend is checked first; transient failures are retried
up to ``MAX_ATTEMPTS`` times with backoff; a reply that fails the schema gets one
correction; any other failure moves on to the ``fallback`` role. Every attempt is
written as an ``llm_calls`` row with metadata only.
"""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ValidationError

from freelancer_agent.config import (
    DEFAULT_SECRET_SOURCES,
    ConfigError,
    LlmConfig,
    ModelConfig,
    Provider,
    SecretName,
    SecretSource,
    require_secret,
)
from freelancer_agent.llm import anthropic_adapter, gemini_adapter, openai_adapter
from freelancer_agent.llm.policy import (
    MAX_ATTEMPTS,
    MAX_PROMPT_BYTES,
    MAX_TIMEOUTS,
    correction_message,
    cost_usd_micros,
    declared_fields,
    json_schema_for,
    retry_wait_seconds,
    utf8_size,
    worst_case_input_tokens,
)
from freelancer_agent.llm.types import (
    BudgetExceededError,
    CallRecorder,
    LlmCallRecord,
    LLMError,
    LLMResult,
    LLMUnavailableError,
    Outcome,
    PermanentLLMError,
    ProviderAdapter,
    RefusalError,
    Role,
    SchemaError,
    TransientLLMError,
    TruncatedError,
    Usage,
)

_OUTCOMES: tuple[tuple[type[LLMError], Outcome], ...] = (
    (TransientLLMError, "transient"),
    (RefusalError, "refusal"),
    (TruncatedError, "truncated"),
    (PermanentLLMError, "permanent"),
)


def _outcome(error: LLMError) -> Outcome:
    for kind, name in _OUTCOMES:
        if isinstance(error, kind):
            return name
    raise TypeError(f"an adapter raised an unclassified {type(error).__name__}")


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RoleModel:
    adapter: ProviderAdapter
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal


@dataclass(frozen=True, slots=True)
class CallContext:
    trace_id: str
    prompt_version: str
    draft_id: str | None = None
    project_id: int | None = None


@dataclass(frozen=True, slots=True)
class Timing:
    """Clocks and waiting, injectable so tests neither sleep nor depend on the date."""

    clock: Callable[[], datetime] = _utc_now
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    jitter: Callable[[], float] = random.random


@dataclass(frozen=True, slots=True)
class _Outcome:
    usage: Usage | None
    outcome: Outcome
    error: str | None
    # Worst case usage charged when a reply may have been billed but was lost;
    # it prices the row but is not logged as token counts.
    estimate: Usage | None = None


@dataclass(slots=True)
class _Call[T: BaseModel]:
    system: str
    user: str
    schema: type[T]
    json_schema: dict[str, Any]
    known_fields: frozenset[str]
    context: CallContext
    attempts: int = 0
    cost_usd_micros: int = 0


class LLMService:
    def __init__(
        self,
        roles: Mapping[Role, RoleModel],
        recorder: CallRecorder,
        *,
        daily_budget_usd_micros: int,
        timing: Timing | None = None,
    ) -> None:
        if daily_budget_usd_micros <= 0:
            raise ValueError("the daily budget must be positive")
        self._roles = dict(roles)
        self._recorder = recorder
        self._budget = daily_budget_usd_micros
        self._timing = timing or Timing()

    def complete[T: BaseModel](
        self, role: Role, *, system: str, user: str, schema: type[T], context: CallContext
    ) -> LLMResult[T]:
        """A validated ``schema`` instance from ``role``, or from the fallback role.

        Raises ``BudgetExceededError`` when today's spend reached the cap, and
        ``LLMUnavailableError`` when the role and its fallback both failed.
        """
        if role not in self._roles:
            raise ValueError(f"no model is configured for role {role.value}")
        if utf8_size(system, user) > MAX_PROMPT_BYTES:
            raise ValueError(f"the prompt is longer than {MAX_PROMPT_BYTES} UTF-8 bytes")
        chain = [role]
        if role is not Role.FALLBACK and Role.FALLBACK in self._roles:
            chain.append(Role.FALLBACK)
        json_schema = json_schema_for(schema)
        call = _Call(system, user, schema, json_schema, declared_fields(json_schema), context)
        last_code = "no_attempt"
        answered = False
        for target in chain:
            outcome = self._run(target, call)
            if not isinstance(outcome, LLMError):
                return outcome
            last_code = outcome.code
            answered = answered or outcome.usage is not None or isinstance(outcome, SchemaError)
        raise LLMUnavailableError(f"unavailable:{last_code}"[:64], answered=answered)

    def _run[T: BaseModel](self, role: Role, call: _Call[T]) -> LLMResult[T] | LLMError:
        model = self._roles[role]
        # Transformed once per role: providers accept different schema subsets.
        wire_schema = model.adapter.wire_schema(call.json_schema)
        wire_text = json.dumps(wire_schema)
        request = call.user
        corrected = False
        transient_failures = 0
        billed_losses = 0
        while True:
            self._check_budget()
            call.attempts += 1
            started = self._timing.monotonic()
            try:
                completion = model.adapter.complete(
                    system=call.system, user=request, json_schema=wire_schema
                )
            except LLMError as exc:
                estimate = None
                if exc.usage is None and exc.maybe_billed:
                    billed_losses += 1
                    estimate = Usage(
                        worst_case_input_tokens(call.system, request, wire_text),
                        model.adapter.max_tokens,
                    )
                self._record(
                    role,
                    model,
                    call,
                    started,
                    _Outcome(exc.usage, _outcome(exc), exc.code, estimate),
                )
                if (
                    isinstance(exc, TransientLLMError)
                    and transient_failures + 1 < MAX_ATTEMPTS
                    and billed_losses < MAX_TIMEOUTS
                ):
                    transient_failures += 1
                    self._timing.sleep(
                        retry_wait_seconds(
                            transient_failures, self._timing.jitter(), exc.retry_after_s
                        )
                    )
                    continue
                return exc
            try:
                value = call.schema.model_validate_json(completion.text)
            except ValidationError as exc:
                code = f"schema_errors:{exc.error_count()}"
                self._record(
                    role, model, call, started, _Outcome(completion.usage, "schema_invalid", code)
                )
                if corrected:
                    return SchemaError("schema_invalid")
                corrected = True
                request = correction_message(call.user, exc, call.known_fields)
                continue
            self._record(role, model, call, started, _Outcome(completion.usage, "ok", None))
            return LLMResult(
                value=value,
                role=role,
                provider=model.adapter.provider,
                model=model.adapter.model,
                attempts=call.attempts,
                cost_usd_micros=call.cost_usd_micros,
            )

    def _check_budget(self) -> None:
        day_start = self._timing.clock().replace(hour=0, minute=0, second=0, microsecond=0)
        if self._recorder.llm_cost_since(day_start) >= self._budget:
            raise BudgetExceededError("daily_llm_budget")

    def _record(
        self, role: Role, model: RoleModel, call: _Call[Any], started: float, result: _Outcome
    ) -> None:
        usage = result.usage
        priced = usage or result.estimate
        cost = 0
        if priced is not None:
            cost = cost_usd_micros(
                priced.input_tokens,
                priced.output_tokens,
                model.input_usd_per_mtok,
                model.output_usd_per_mtok,
            )
        call.cost_usd_micros += cost
        self._recorder.record_llm_call(
            LlmCallRecord(
                trace_id=call.context.trace_id,
                draft_id=call.context.draft_id,
                project_id=call.context.project_id,
                role=role,
                provider=model.adapter.provider,
                model=model.adapter.model,
                prompt_version=call.context.prompt_version,
                input_tokens=None if usage is None else usage.input_tokens,
                output_tokens=None if usage is None else usage.output_tokens,
                latency_ms=max(0, round((self._timing.monotonic() - started) * 1000)),
                cost_usd_micros=cost,
                outcome=result.outcome,
                error=result.error,
            )
        )


_KEYS: Mapping[Provider, SecretName] = {
    "anthropic": "anthropic_api_key",
    "openai": "openai_api_key",
    "gemini": "gemini_api_key",
}
BASE_URLS: Mapping[Provider, str] = {
    "anthropic": anthropic_adapter.API_BASE_URL,
    "openai": openai_adapter.API_BASE_URL,
    "gemini": gemini_adapter.API_BASE_URL,
}


def build_role_models(
    llm: LlmConfig,
    roles: Iterable[Role],
    *,
    secrets: Sequence[SecretSource] = DEFAULT_SECRET_SOURCES,
    base_urls: Mapping[Provider, str] = BASE_URLS,
) -> dict[Role, RoleModel]:
    """Models for the requested roles only, so an unused role's provider is not needed.

    ``base_urls`` exists for tests (local stub servers); the runner uses the
    providers' public endpoints.
    """
    built: dict[Role, RoleModel] = {}
    for role in roles:
        config = getattr(llm, role.value)
        if config is None:
            continue
        if config.input_usd_per_mtok is None or config.output_usd_per_mtok is None:
            raise ConfigError(f"llm.{role.value} needs prices: the daily spend cap depends on them")
        adapter = _adapter(config, secrets, base_urls[config.provider])
        built[role] = RoleModel(adapter, config.input_usd_per_mtok, config.output_usd_per_mtok)
    return built


def _adapter(
    config: ModelConfig, secrets: Sequence[SecretSource], base_url: str
) -> ProviderAdapter:
    api_key = require_secret(_KEYS[config.provider], secrets).get_secret_value()
    match config.provider:
        case "anthropic":
            return anthropic_adapter.AnthropicAdapter(config, api_key=api_key, base_url=base_url)
        case "openai":
            return openai_adapter.OpenAIAdapter(config, api_key=api_key, base_url=base_url)
        case "gemini":
            return gemini_adapter.GeminiAdapter(config, api_key=api_key, base_url=base_url)
