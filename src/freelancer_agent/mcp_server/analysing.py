"""The rating and the value analysis of the hourly run, for a project Claude Code asks about.

The same models, prompts and price rules. What the owner's computer has is the stored
project, so the names of its skills are missing and only their numbers can be told.
"""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.money import from_minor
from freelancer_agent.freelancer.mapping import UnusableProjectError
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.service import RUN_TIME, Allowance, LLMService
from freelancer_agent.llm.types import (
    AllowanceUsedUpError,
    BudgetExceededError,
    LLMUnavailableError,
    Role,
)
from freelancer_agent.mcp_server.proposing import OPEN, RefusedError, price_limits
from freelancer_agent.pipeline.analysis import Analysed, Skipped, Triaged, analyse, triage
from freelancer_agent.store.reading import Row

ANALYSIS: Final = (Role.TRIAGE, Role.ANALYST, Role.FALLBACK)
MICROS: Final = 1_000_000
# A single attempt has a time limit of its own and may end after it.
MAX_SECONDS: Final = 600


@dataclass(frozen=True, slots=True)
class Rated:
    triaged: Triaged
    analysed: Analysed


def for_one_call(llm: LLMService, config: AppConfig, *, spent: int) -> LLMService:
    """The models with the limits of one run. ``spent`` is what this computer used today: a
    post that makes Claude Code ask again and again must leave the hourly run its half."""
    left = int(config.caps.daily_llm_budget_usd * MICROS) // 2 - spent
    if left <= 0:
        raise RefusedError(
            "this computer used its half of the budget for models until midnight UTC"
        )
    until = time.monotonic() + MAX_SECONDS
    budget = min(int(config.caps.run_llm_budget_usd * MICROS), left)
    return llm.within(Allowance(budget, expired=lambda: time.monotonic() >= until))


def rate(llm: LLMService, project: Project, config: AppConfig, *, trace_id: str) -> Rated:
    """Raises ``RefusedError`` with the reason when there is no analysis."""
    with refusing():
        triaged = triage(llm, project, config, trace_id=trace_id)
        analysed = analyse(llm, project, triaged, config, trace_id=trace_id)
    if isinstance(analysed, Skipped):
        raise RefusedError(
            "the owner's minimum for the estimated hours is above the budget of the project"
        )
    return Rated(triaged, analysed)


@contextmanager
def refusing() -> Generator[None]:
    """Says in words why the models gave nothing."""
    try:
        yield
    except UnusableProjectError:
        raise RefusedError("the budget of the project cannot be used") from None
    except BudgetExceededError:
        raise RefusedError(
            "the budget for models is used up until midnight UTC, also for the hourly run"
        ) from None
    except AllowanceUsedUpError as error:
        what = "took too long" if error.code == RUN_TIME else "cost more than one call may"
        raise RefusedError(f"the models {what}") from None
    except LLMUnavailableError as error:
        raise RefusedError(f"the models gave no usable answer: {error.code}") from None


def open_project(row: Row | None, config: AppConfig) -> tuple[Row, Project]:
    """The row, and the project in it as the pipeline reads it, if one could bid on it."""
    if row is None:
        raise RefusedError("no such project is stored")
    if row["status"] != OPEN:
        raise RefusedError("the project is not open for bids")
    price_limits(row, config)  # Refuses a budget nobody can bid on, before it costs anything.
    average, maximum = row["bid_avg_minor"], row["budget_max_minor"]
    project = Project.model_validate(
        {
            "id": row["id"],
            "title": row["title"],
            "description": row["description"],
            "status": row["status"],
            "type": row["type"],
            "currency": {"code": row["currency"], "exchange_rate": row["exchange_rate"]},
            "budget": {
                "minimum": from_minor(row["budget_min_minor"]),
                "maximum": None if maximum is None else from_minor(maximum),
            },
            "bid_stats": {
                "bid_count": row["bid_count"],
                "bid_avg": None if average is None else from_minor(average),
            },
            "jobs": [{"id": number, "name": f"skill {number}"} for number in row["skill_ids"]],
            "time_submitted": int(row["submitted_at"].timestamp()),
        }
    )
    return row, project
