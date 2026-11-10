"""The LLM service end to end: real SDK, real HTTP to a stub, real call log in Postgres.

Every attempt is recorded through the repository acting as the runner's role
(fa_drafter), so the llm_calls grants are exercised too.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
from pydantic import BaseModel, ConfigDict, Field

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.anthropic_adapter import AnthropicAdapter
from freelancer_agent.llm.service import CallContext, LLMService, RoleModel, Timing
from freelancer_agent.llm.types import BudgetExceededError, LlmCallRecord, LLMUnavailableError, Role
from freelancer_agent.store.repository import Repository
from tests.fixtures.anthropic_stub import Reply, StubAnthropic, api_error, message
from tests.fixtures.postgres import as_role

Conn = psycopg.Connection[Any]
TRIAGE_MODEL = "claude-haiku-5-5"
FALLBACK_MODEL = "claude-sonnet-5-5"
VALID = '{"fit_score": 82, "reasons": ["python", "scraping"]}'
CONTEXT = CallContext(trace_id="trace-1", prompt_version="triage@1")


class Triage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fit_score: int = Field(ge=0, le=100)
    reasons: list[str]


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def role_model(stub: StubAnthropic, model: str, **config: Any) -> RoleModel:
    settings: dict[str, Any] = {"provider": "anthropic", "model": model, "effort": "low"}
    settings.update(config)
    adapter = AnthropicAdapter(
        ModelConfig.model_validate(settings), api_key="test-key", base_url=stub.base_url
    )
    return RoleModel(adapter, Decimal("0.10"), Decimal("0.50"))


@pytest.fixture
def repo(db: Conn) -> Repository:
    as_role(db, "fa_drafter")
    return Repository(db)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


def service(
    stub: StubAnthropic,
    repo: Repository,
    sleeps: Sleeps,
    *,
    fallback: bool = True,
    budget: int = 10_000_000,
    **triage_config: Any,
) -> LLMService:
    roles = {Role.TRIAGE: role_model(stub, TRIAGE_MODEL, **triage_config)}
    if fallback:
        roles[Role.FALLBACK] = role_model(stub, FALLBACK_MODEL)
    return LLMService(
        roles,
        repo,
        daily_budget_usd_micros=budget,
        timing=Timing(sleep=sleeps, jitter=lambda: 0.5),
    )


def call(llm: LLMService) -> Triage:
    return llm.complete(
        Role.TRIAGE, system="Rate the project.", user="Project text", schema=Triage, context=CONTEXT
    ).value


def logged(db: Conn) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT role, model, outcome, error, input_tokens, output_tokens, cost_usd_micros"
        " FROM llm_calls ORDER BY created_at, id"
    ).fetchall()


class TestSuccess:
    def test_a_valid_reply_is_validated_logged_and_priced(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.text(TRIAGE_MODEL, VALID)
        result = service(anthropic_stub, repo, sleeps).complete(
            Role.TRIAGE,
            system="Rate the project.",
            user="Project text",
            schema=Triage,
            context=CONTEXT,
        )
        assert result.value == Triage(fit_score=82, reasons=["python", "scraping"])
        # 1000 input tokens at 0.10 and 200 output tokens at 0.50 USD per million.
        assert (result.role, result.attempts, result.cost_usd_micros) == (Role.TRIAGE, 1, 200)
        assert logged(db) == [("triage", TRIAGE_MODEL, "ok", None, 1000, 200, 200)]
        row = db.execute("SELECT trace_id, prompt_version, provider FROM llm_calls").fetchone()
        assert row == ("trace-1", "triage@1", "anthropic")

    def test_the_request_uses_structured_output_and_effort_never_temperature(
        self, anthropic_stub: StubAnthropic, repo: Repository, sleeps: Sleeps
    ) -> None:
        anthropic_stub.text(TRIAGE_MODEL, VALID)
        call(service(anthropic_stub, repo, sleeps))
        (request,) = anthropic_stub.requests
        assert request.path == "/v1/messages"
        # SDK 2.x sends the API key as a bearer token.
        assert request.headers["authorization"] == "Bearer test-key"
        assert request.headers["anthropic-version"] == "2026-10-21"
        body = request.body
        assert (body["model"], body["max_tokens"], body["system"]) == (
            TRIAGE_MODEL,
            16000,
            "Rate the project.",
        )
        assert body["messages"] == [{"role": "user", "content": "Project text"}]
        output = body["output_config"]
        assert output["effort"] == "low"
        assert output["format"]["type"] == "json_schema"
        assert output["format"]["schema"]["additionalProperties"] is False
        assert "temperature" not in body
        assert "tools" not in body


class TestRetries:
    def test_rate_limits_and_overload_are_retried_with_backoff(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.reply(
            TRIAGE_MODEL,
            api_error(429, "rate_limit_error"),
            api_error(529, "overloaded_error"),
            Reply(body=message(VALID, model=TRIAGE_MODEL)),
        )
        assert call(service(anthropic_stub, repo, sleeps)).fit_score == 82
        assert [row[2:4] for row in logged(db)] == [
            ("transient", "http_429"),
            ("transient", "http_529"),
            ("ok", None),
        ]
        # Equal jitter at 0.5: three quarters of 1 s, then of 2 s.
        assert sleeps.calls == [0.75, 1.5]

    def test_a_timeout_is_retried(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.reply(
            TRIAGE_MODEL,
            Reply(body=message(VALID, model=TRIAGE_MODEL), delay_s=1.5),
            Reply(body=message(VALID, model=TRIAGE_MODEL)),
        )
        llm = service(anthropic_stub, repo, sleeps, timeout_s=0.3)
        assert call(llm).fit_score == 82
        assert [row[2:4] for row in logged(db)] == [("transient", "timeout"), ("ok", None)]

    def test_three_transient_failures_move_to_the_fallback(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.reply(TRIAGE_MODEL, api_error(500, "api_error"))
        anthropic_stub.text(FALLBACK_MODEL, VALID)
        result = service(anthropic_stub, repo, sleeps).complete(
            Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT
        )
        assert (result.role, result.model, result.attempts) == (Role.FALLBACK, FALLBACK_MODEL, 4)
        assert [row[:3] for row in logged(db)] == [
            ("triage", TRIAGE_MODEL, "transient"),
            ("triage", TRIAGE_MODEL, "transient"),
            ("triage", TRIAGE_MODEL, "transient"),
            ("fallback", FALLBACK_MODEL, "ok"),
        ]
        assert len(sleeps.calls) == 2  # between the three attempts, none before the fallback


class TestSchemaCorrection:
    def test_an_invalid_reply_gets_one_correction_without_quoting_it(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.text(TRIAGE_MODEL, '{"fit_score": 150, "reasons": []}', VALID)
        assert call(service(anthropic_stub, repo, sleeps)).fit_score == 82
        retry = anthropic_stub.requests[1].body["messages"][0]["content"]
        assert retry.startswith("Project text\n\nYour previous reply did not match")
        assert "fit_score: less_than_equal" in retry
        assert "150" not in retry
        assert [row[2:4] for row in logged(db)] == [
            ("schema_invalid", "schema_errors:1"),
            ("ok", None),
        ]
        assert sleeps.calls == []

    def test_a_second_invalid_reply_moves_to_the_fallback(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.text(TRIAGE_MODEL, "not json")
        anthropic_stub.text(FALLBACK_MODEL, VALID)
        llm = service(anthropic_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        assert [row[2] for row in logged(db)] == ["schema_invalid", "schema_invalid", "ok"]


@dataclass(frozen=True)
class NoRetryCase:
    reply: Reply
    # The logged row: outcome, error, input tokens, output tokens, cost.
    row: tuple[str, str, int | None, int | None, int]


REFUSED = message(
    "",
    model=TRIAGE_MODEL,
    stop_reason="refusal",
    stop_details={"type": "refusal", "category": "cyber", "explanation": "x"},
)
TRUNCATED = message('{"fit_score": 8', model=TRIAGE_MODEL, stop_reason="max_tokens")


class TestNoRetry:
    @pytest.mark.parametrize(
        "case",
        [
            NoRetryCase(Reply(body=REFUSED), ("refusal", "refusal:cyber", 1000, 200, 200)),
            NoRetryCase(Reply(body=TRUNCATED), ("truncated", "max_tokens", 1000, 200, 200)),
            NoRetryCase(
                api_error(400, "invalid_request_error"), ("permanent", "http_400", None, None, 0)
            ),
        ],
        ids=["refusal", "truncated", "bad_request"],
    )
    def test_a_failure_retrying_cannot_fix_goes_straight_to_the_fallback(
        self,
        anthropic_stub: StubAnthropic,
        repo: Repository,
        db: Conn,
        sleeps: Sleeps,
        case: NoRetryCase,
    ) -> None:
        anthropic_stub.reply(TRIAGE_MODEL, case.reply)
        anthropic_stub.text(FALLBACK_MODEL, VALID)
        llm = service(anthropic_stub, repo, sleeps)
        result = llm.complete(Role.TRIAGE, system="s", user="u", schema=Triage, context=CONTEXT)
        assert result.role is Role.FALLBACK
        first, second = logged(db)
        # Tokens of a refused or truncated reply are paid for, so they are counted.
        assert first == ("triage", TRIAGE_MODEL, *case.row)
        assert second[2] == "ok"
        assert len(anthropic_stub.requests_for(TRIAGE_MODEL)) == 1
        assert sleeps.calls == []

    def test_without_a_fallback_the_failure_surfaces_as_a_code(
        self, anthropic_stub: StubAnthropic, repo: Repository, sleeps: Sleeps
    ) -> None:
        anthropic_stub.reply(TRIAGE_MODEL, api_error(401, "authentication_error"))
        with pytest.raises(LLMUnavailableError) as caught:
            call(service(anthropic_stub, repo, sleeps, fallback=False))
        assert caught.value.code == "unavailable:http_401"
        assert caught.value.__context__ is None
        assert caught.value.__cause__ is None


class TestBudget:
    def test_no_call_is_made_once_the_daily_budget_is_spent(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        anthropic_stub.text(TRIAGE_MODEL, VALID)
        repo.record_llm_call(
            LlmCallRecord(
                "earlier",
                None,
                None,
                Role.ANALYST,
                "anthropic",
                FALLBACK_MODEL,
                "value@1",
                1000,
                100,
                900,
                5000,
                "ok",
                None,
            )
        )
        (now,) = db.execute("SELECT now()").fetchone() or (None,)
        assert isinstance(now, datetime)
        llm = LLMService(
            {Role.TRIAGE: role_model(anthropic_stub, TRIAGE_MODEL)},
            repo,
            daily_budget_usd_micros=5000,
            timing=Timing(clock=lambda: now, sleep=sleeps),
        )
        with pytest.raises(BudgetExceededError):
            call(llm)
        assert anthropic_stub.requests == []

    def test_spend_from_earlier_days_does_not_count(
        self, anthropic_stub: StubAnthropic, repo: Repository, db: Conn, sleeps: Sleeps
    ) -> None:
        repo.record_llm_call(
            LlmCallRecord(
                "earlier",
                None,
                None,
                Role.ANALYST,
                "anthropic",
                FALLBACK_MODEL,
                "value@1",
                1000,
                100,
                900,
                5000,
                "ok",
                None,
            )
        )
        assert repo.llm_cost_since(datetime(2999, 1, 1).astimezone()) == 0
        assert repo.llm_cost_since(datetime(2000, 1, 1).astimezone()) == 5000
