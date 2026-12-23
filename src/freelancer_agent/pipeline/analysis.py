"""Triage, value analysis and the price suggestion for one project (spec 4.5, steps 6 to 9).

Each model call gets facts computed by code and the client's own text as
untrusted data (ADR 0005), and returns a schema validated object. Nothing the
model says changes a cap, a threshold or a floor: the fit it reports is combined
with a deterministic skill overlap by the selection rules, and its price goes
through the deterministic price policy (ADR 0006), which also runs the second
floor check now that an hours estimate exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.injection_heuristics import (
    INJECTION_FLAG_PREFIX,
    InjectionSignal,
    scan_untrusted,
)
from freelancer_agent.domain.money import MINOR_PER_UNIT
from freelancer_agent.domain.pricing_policy import (
    MAX_AMOUNT,
    MAX_HOURS,
    MAX_PERIOD_DAYS,
    MIN_PERIOD_DAYS,
    FloorAboveCeilingError,
    PolicyResult,
    ProjectType,
    apply_policy,
)
from freelancer_agent.domain.selection import SkipReason, skill_overlap
from freelancer_agent.freelancer.mapping import pricing_context
from freelancer_agent.freelancer.schemas import Project
from freelancer_agent.llm.service import CallContext, LLMService
from freelancer_agent.llm.types import Role
from freelancer_agent.prompts import clip, facts, load, sendable, untrusted
from freelancer_agent.store.repository import AnalysisRecord

TRIAGE = load("triage", 2)
VALUE = load("value", 1)
# UTF-8 bytes of client text per call. Triage reads as much as the value analysis:
# bait it did not see would be found out only by the dearer model. With the system
# rules, the facts and a schema correction, a request stays below the service's
# MAX_PROMPT_BYTES (a test checks the worst case), so no post can make a call
# impossible.
DESCRIPTION_BYTES = 40_000
TITLE_BYTES = 1_000
# Skill names come from Freelancer's catalogue; each is bounded anyway.
SKILL_NAME_CHARS = 60
MAX_SKILLS_LISTED = 30

Point = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Sentences = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
Hours = Annotated[int, Field(ge=1, le=int(MAX_HOURS))]
Worth = Annotated[int, Field(ge=0, le=int(MAX_AMOUNT))]


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TriageOutput(_Output):
    fit_score: int = Field(ge=0, le=100)
    reasons: list[Point] = Field(max_length=5)
    red_flags: list[Point] = Field(max_length=5)


class PriceSuggestion(_Output):
    amount: Decimal = Field(gt=0, le=MAX_AMOUNT, decimal_places=2, allow_inf_nan=False)
    period_days: int = Field(ge=MIN_PERIOD_DAYS, le=MAX_PERIOD_DAYS)
    rationale: Sentences


class ValueOutput(_Output):
    est_hours_low: Hours
    est_hours_high: Hours
    complexity: Literal["low", "medium", "high"]
    budget_realism: Literal["below_market", "fair", "above_market"]
    scope_risks: list[Point] = Field(max_length=5)
    worth_low: Worth
    worth_high: Worth
    rationale: Sentences
    price: PriceSuggestion

    @model_validator(mode="after")
    def _ranges(self) -> Self:
        if self.est_hours_low > self.est_hours_high:
            raise ValueError("est_hours_low must not exceed est_hours_high")
        if self.worth_low > self.worth_high:
            raise ValueError("worth_low must not exceed worth_high")
        return self


@dataclass(frozen=True, slots=True)
class Triaged:
    project_id: int
    llm_fit: int
    skill_overlap: Decimal
    reasons: tuple[str, ...]
    red_flags: tuple[str, ...]
    signals: tuple[InjectionSignal, ...]


@dataclass(frozen=True, slots=True)
class Analysed:
    """Everything step 11 needs besides the proposal text."""

    record: AnalysisRecord
    policy: PolicyResult
    period_days: int
    injection_flag: bool


@dataclass(frozen=True, slots=True)
class Skipped:
    reason: SkipReason


def triage(llm: LLMService, project: Project, config: AppConfig, *, trace_id: str) -> Triaged:
    """The model's fit judgement plus the deterministic skill overlap and text signals."""
    own = frozenset(config.discovery.skill_ids)
    required = frozenset(job.id for job in project.jobs)
    overlap = skill_overlap(required, own)
    signals = scan_untrusted(f"{project.title}\n{project.description or ''}")
    warnings = ", ".join(signal.value for signal in signals) or "none"
    user = "\n\n".join(
        (
            facts("facts", [*project_lines(project), _skills_line(project, own)]),
            facts("word_search", [f"warnings about the whole post: {warnings}"]),
            untrusted("project_title", clip(project.title, TITLE_BYTES)),
            untrusted("project_description", clip(project.description, DESCRIPTION_BYTES)),
        )
    )
    output = llm.complete(
        Role.TRIAGE,
        system=TRIAGE.system,
        user=user,
        schema=TriageOutput,
        context=CallContext(trace_id=trace_id, prompt_version=TRIAGE.id, project_id=project.id),
        fallback_when_answered=False,
    ).value
    return Triaged(
        project_id=project.id,
        llm_fit=output.fit_score,
        skill_overlap=overlap,
        reasons=tuple(output.reasons),
        red_flags=tuple(output.red_flags),
        signals=signals,
    )


def analyse(
    llm: LLMService, project: Project, triaged: Triaged, config: AppConfig, *, trace_id: str
) -> Analysed | Skipped:
    """Value analysis and a policy checked price, or the reason to skip the project.

    Raises ``UnusableProjectError`` for a project without usable pricing (the
    prefilter already skips those) and the service's errors when the model
    cannot be reached within budget.
    """
    if triaged.project_id != project.id:
        raise ValueError("the triage result belongs to another project")
    # The client may have changed the text since triage read it.
    signals = tuple(
        dict.fromkeys(
            (
                *triaged.signals,
                *scan_untrusted(f"{project.title}\n{project.description or ''}"),
            )
        )
    )
    ctx = pricing_context(project)
    user = "\n\n".join(
        (
            facts("facts", [*project_lines(project), _competition(project)]),
            untrusted("project_title", clip(project.title, TITLE_BYTES)),
            untrusted("project_description", clip(project.description, DESCRIPTION_BYTES)),
        )
    )
    value = llm.complete(
        Role.ANALYST,
        system=VALUE.system,
        user=user,
        schema=ValueOutput,
        context=CallContext(trace_id=trace_id, prompt_version=VALUE.id, project_id=project.id),
        fallback_when_answered=False,
    ).value
    try:
        # Second floor check (ADR 0006): the estimate can raise the floor.
        policy = apply_policy(value.price.amount, ctx, config.pricing, Decimal(value.est_hours_low))
    except FloorAboveCeilingError:
        return Skipped(SkipReason.FLOOR_ABOVE_CEILING)
    record = AnalysisRecord(
        fit_score=triaged.llm_fit,
        skill_overlap=triaged.skill_overlap,
        est_hours_low=Decimal(value.est_hours_low),
        est_hours_high=Decimal(value.est_hours_high),
        complexity=value.complexity,
        worth_low_minor=value.worth_low * MINOR_PER_UNIT,
        worth_high_minor=value.worth_high * MINOR_PER_UNIT,
        budget_realism=value.budget_realism,
        competition_summary=_competition(project),
        red_flags=(
            *triaged.red_flags,
            *(f"scope: {risk}" for risk in value.scope_risks),
            *(INJECTION_FLAG_PREFIX + signal.value for signal in signals),
        ),
        prompt_versions=f"{TRIAGE.id},{VALUE.id}",
        price_rationale=value.price.rationale,
    )
    return Analysed(
        record=record,
        policy=policy,
        period_days=value.price.period_days,
        injection_flag=bool(signals),
    )


def project_lines(project: Project) -> list[str]:
    """Facts about the project that code computed: type, currency and budget."""
    budget = project.budget
    kind = "an hourly rate" if project.type == ProjectType.HOURLY else "a fixed price"
    maximum = "no maximum" if budget.maximum is None else f"{budget.maximum}"
    return [
        f"project type: {project.type} (the budget is {kind})",
        f"currency: {project.currency.code}",
        f"budget: {budget.minimum} to {maximum} {project.currency.code}",
    ]


def _skills_line(project: Project, own: frozenset[int]) -> str:
    jobs = project.jobs[:MAX_SKILLS_LISTED]
    matched = [_skill(job.name) for job in jobs if job.id in own]
    missing = [_skill(job.name) for job in jobs if job.id not in own]
    return (
        f"required skills the developer has: {', '.join(matched) or 'none'}; "
        f"required skills the developer lacks: {', '.join(missing) or 'none'}"
    )


def _skill(name: str) -> str:
    # One line of at most SKILL_NAME_CHARS: a catalogue name never needs more.
    return " ".join(sendable(name).split())[:SKILL_NAME_CHARS]


def _competition(project: Project) -> str:
    stats = project.bid_stats
    average = (
        "no average bid"
        if stats.bid_avg is None
        else f"average bid {stats.bid_avg} {project.currency.code}"
    )
    return f"competing bids: {stats.bid_count}, {average}"
