"""What the adapter E2E suites share: an output schema, a service, the call log."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import psycopg
import pytest
from pydantic import BaseModel, ConfigDict, Field

from freelancer_agent.config import ModelConfig
from freelancer_agent.llm.service import CallContext, LLMService, RoleModel, Timing
from freelancer_agent.llm.types import Role
from freelancer_agent.store.repository import Repository
from tests.fixtures.postgres import as_role

Conn = psycopg.Connection[Any]
VALID = '{"fit_score": 82, "reasons": ["python", "scraping"]}'
CONTEXT = CallContext(trace_id="trace-1", prompt_version="triage@2")


class Triage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fit_score: int = Field(ge=0, le=100)
    reasons: list[str]


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def repo(db: Conn) -> Repository:
    as_role(db, "fa_drafter")
    return Repository(db)


@pytest.fixture
def sleeps() -> Sleeps:
    return Sleeps()


def model_config(provider: str, model: str, **config: Any) -> ModelConfig:
    settings: dict[str, Any] = {"provider": provider, "model": model, "effort": "low"}
    settings.update(config)
    if settings.get("timeout_s", 60) < 1:
        # A sub second timeout keeps timeout tests fast; the config rule tying
        # max_tokens to timeout_s would reject it, so it is built unvalidated.
        return ModelConfig.model_construct(**settings)
    return ModelConfig.model_validate(settings)


def llm_service(
    roles: Mapping[Role, RoleModel], repo: Repository, sleeps: Sleeps, *, budget: int = 10_000_000
) -> LLMService:
    return LLMService(
        roles, repo, daily_budget_usd_micros=budget, timing=Timing(sleep=sleeps, jitter=lambda: 0.5)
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
