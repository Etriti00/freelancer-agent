"""Choosing which projects get a draft, given a small and scarce bid allowance.

Pure functions only. Every pending draft may become a bid, so it counts against
the allowance before it is sent; one bid is kept in reserve for the owner.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from freelancer_agent.config import AppConfig, CapsConfig
from freelancer_agent.domain.pricing_policy import (
    FloorAboveCeilingError,
    PricingContext,
    ProjectType,
    price_bounds,
)

# Fit combines the LLM judgement with a deterministic skill overlap so a single
# model output cannot carry a project alone. Weights sum to 100.
LLM_FIT_WEIGHT = Decimal("0.75")
SKILL_OVERLAP_WEIGHT = Decimal(25)
# Among projects that fit, fewer competing bids and fresher posts rank higher.
COMPETITION_WEIGHT = Decimal(15)
FRESHNESS_WEIGHT = Decimal(10)
FRESHNESS_HORIZON_HOURS = Decimal(24)


class SkipReason(StrEnum):
    ALREADY_BID = "already_bid"
    LANGUAGE = "language"
    UNSUPPORTED_CURRENCY = "unsupported_currency"
    EXCLUDED_COUNTRY = "excluded_country"
    # Some countries are excluded and the client does not show one.
    UNKNOWN_COUNTRY = "unknown_country"
    NO_SKILL_OVERLAP = "no_skill_overlap"
    TOO_MANY_BIDS = "too_many_bids"
    BUDGET_BELOW_MIN = "budget_below_min"
    BUDGET_ABOVE_MAX = "budget_above_max"
    FLOOR_ABOVE_CEILING = "floor_above_ceiling"
    # Both proposal attempts were blocked by the checks or rejected by the critic.
    PROPOSAL_REJECTED = "proposal_rejected"
    # The models kept refusing or garbling their answers about this project.
    MODEL_FAILED = "model_failed"
    # Its budget or currency can no longer be used, or stored.
    UNUSABLE = "unusable"


@dataclass(frozen=True, slots=True)
class ProjectFacts:
    """Deterministic facts about a project, already validated at the API boundary."""

    project_id: int
    pricing: PricingContext
    skill_ids: frozenset[int]
    bid_count: int
    language: str
    client_country: str | None
    already_bid: bool


@dataclass(frozen=True, slots=True)
class BidBudget:
    remaining_bids: int
    drafts_pending: int
    drafted_today: int

    def __post_init__(self) -> None:
        if min(self.remaining_bids, self.drafts_pending, self.drafted_today) < 0:
            raise ValueError("bid budget counts must not be negative")


@dataclass(frozen=True, slots=True)
class Candidate:
    project_id: int
    llm_fit: int
    skill_overlap: Decimal
    bid_count: int
    age_hours: Decimal

    def __post_init__(self) -> None:
        if isinstance(self.llm_fit, bool) or not 0 <= self.llm_fit <= 100:
            raise ValueError("llm_fit must be 0 to 100")
        if not (self.skill_overlap.is_finite() and self.age_hours.is_finite()):
            raise ValueError("skill_overlap and age_hours must be finite")
        if not Decimal(0) <= self.skill_overlap <= Decimal(1):
            raise ValueError("skill_overlap must be 0 to 1")
        if self.bid_count < 0 or self.age_hours < 0:
            raise ValueError("bid_count and age_hours must not be negative")


def drafting_slots(budget: BidBudget, caps: CapsConfig) -> int:
    """How many new drafts this run may create without overspending bids."""
    by_bids = budget.remaining_bids - caps.bids_kept_in_reserve - budget.drafts_pending
    by_day = caps.max_drafts_per_day - budget.drafted_today
    return max(0, min(caps.max_drafts_per_run, by_day, by_bids))


def skill_overlap(project_skills: frozenset[int], own_skills: frozenset[int]) -> Decimal:
    """Share of the project's required skills that the owner has (0 to 1)."""
    if not project_skills:
        return Decimal(0)
    return Decimal(len(project_skills & own_skills)) / Decimal(len(project_skills))


def prefilter(facts: ProjectFacts, config: AppConfig) -> SkipReason | None:
    """Cheap deterministic checks that run before any LLM call. ``None`` means keep.

    Checks run in order and stop at the first failure, so the recorded reason is
    the most fundamental one.
    """
    for reason, failed in _prefilter_checks(facts, config):
        if failed:
            return reason
    return None


def _prefilter_checks(facts: ProjectFacts, config: AppConfig) -> Iterator[tuple[SkipReason, bool]]:
    discovery = config.discovery
    pricing = facts.pricing
    yield SkipReason.ALREADY_BID, facts.already_bid
    yield SkipReason.LANGUAGE, facts.language not in discovery.languages
    yield SkipReason.UNSUPPORTED_CURRENCY, pricing.currency not in discovery.supported_currencies
    yield (
        SkipReason.EXCLUDED_COUNTRY,
        facts.client_country is not None and facts.client_country in discovery.excluded_countries,
    )
    yield SkipReason.NO_SKILL_OVERLAP, not facts.skill_ids & frozenset(discovery.skill_ids)
    yield SkipReason.TOO_MANY_BIDS, facts.bid_count > discovery.max_competing_bids
    # Hourly budgets are rates, so the total budget window applies to fixed projects
    # only; hourly projects are governed by the floor and ceiling check.
    is_fixed = pricing.project_type is ProjectType.FIXED
    yield (
        SkipReason.BUDGET_BELOW_MIN,
        is_fixed and pricing.to_usd(pricing.budget_max) < discovery.min_budget_usd,
    )
    yield (
        SkipReason.BUDGET_ABOVE_MAX,
        is_fixed and pricing.to_usd(pricing.budget_min) > discovery.max_budget_usd,
    )
    yield SkipReason.FLOOR_ABOVE_CEILING, _no_acceptable_price(facts, config)


def _no_acceptable_price(facts: ProjectFacts, config: AppConfig) -> bool:
    # Smallest possible floor (zero estimated hours): if even that is above the
    # ceiling, no price satisfies both the owner's minimum and the ceiling.
    try:
        price_bounds(facts.pricing, config.pricing, Decimal(0))
    except FloorAboveCeilingError:
        return True
    return False


def fit_score(candidate: Candidate) -> Decimal:
    """0 to 100: how well the project fits, independent of competition."""
    return LLM_FIT_WEIGHT * candidate.llm_fit + SKILL_OVERLAP_WEIGHT * candidate.skill_overlap


def priority(candidate: Candidate, max_competing_bids: int) -> Decimal:
    competition = Decimal(1) - Decimal(min(candidate.bid_count, max_competing_bids)) / Decimal(
        max_competing_bids
    )
    freshness = Decimal(1) - min(candidate.age_hours, FRESHNESS_HORIZON_HOURS) / (
        FRESHNESS_HORIZON_HOURS
    )
    return fit_score(candidate) + COMPETITION_WEIGHT * competition + FRESHNESS_WEIGHT * freshness


def select_for_drafting(
    candidates: list[Candidate], slots: int | None, config: AppConfig
) -> list[Candidate]:
    """Best fitting candidates above the threshold, deterministic order; at most
    ``slots`` of them, or all with None."""
    if slots is not None and slots <= 0:
        return []
    threshold = Decimal(config.fit.final_threshold)
    eligible = [c for c in candidates if fit_score(c) >= threshold]
    max_bids = config.discovery.max_competing_bids
    eligible.sort(key=lambda c: (-priority(c, max_bids), c.project_id))
    return eligible[:slots]
