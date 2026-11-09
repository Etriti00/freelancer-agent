"""Deterministic price policy around an LLM suggestion (ADR 0006).

Pure functions only. Amounts are ``Decimal`` in the project's currency, in major
units with cent precision. Floors are configured in USD and converted with the
project's Freelancer ``currency.exchange_rate``, which is USD per one unit of the
project currency (checked against live data on 2026-11-09: INR 0.0107, GBP 1.34).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum

from freelancer_agent.config import PricingConfig

CENT = Decimal("0.01")
MIN_PERIOD_DAYS = 1
MAX_PERIOD_DAYS = 365


class ProjectType(StrEnum):
    FIXED = "fixed"
    HOURLY = "hourly"


class FloorAboveCeilingError(ValueError):
    """No price can satisfy both the owner's floor and the over budget ceiling."""


@dataclass(frozen=True, slots=True)
class PricingContext:
    """What the policy needs to know about a project. Hourly budgets are hourly rates."""

    project_type: ProjectType
    currency: str
    usd_per_unit: Decimal
    budget_min: Decimal
    budget_max: Decimal

    def __post_init__(self) -> None:
        if not self.usd_per_unit.is_finite() or self.usd_per_unit <= 0:
            raise ValueError("usd_per_unit must be a positive finite number")
        if not (Decimal(0) <= self.budget_min <= self.budget_max) or self.budget_max <= 0:
            raise ValueError("budget must satisfy 0 <= budget_min <= budget_max and max > 0")

    def to_usd(self, amount: Decimal) -> Decimal:
        return amount * self.usd_per_unit

    def from_usd(self, usd: Decimal) -> Decimal:
        return usd / self.usd_per_unit


@dataclass(frozen=True, slots=True)
class PriceBounds:
    floor: Decimal
    ceiling: Decimal


@dataclass(frozen=True, slots=True)
class PolicyResult:
    amount: Decimal
    bounds: PriceBounds
    adjustments: tuple[str, ...]


class OwnerPriceVerdict(StrEnum):
    ACCEPT = "accept"
    CONFIRM_BELOW_FLOOR = "confirm_below_floor"
    REFUSE_BELOW_FLOOR = "refuse_below_floor"
    CONFIRM_ABOVE_CEILING = "confirm_above_ceiling"
    REFUSE_ABOVE_CEILING = "refuse_above_ceiling"


def _round_up(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_CEILING)


def _round_down(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_FLOOR)


def clamp_hours(est_hours_low: Decimal, ctx: PricingContext, pricing: PricingConfig) -> Decimal:
    """Bound the LLM hours estimate so injected text cannot move the floor freely.

    Below: never negative. Above: no more hours than the ceiling can pay for at the
    minimum rate, so a huge estimate cannot push the floor past the ceiling.
    """
    ceiling_usd = ctx.to_usd(ctx.budget_max) * Decimal(str(pricing.max_over_budget_ratio))
    max_hours = ceiling_usd / pricing.min_hourly_rate_usd
    return min(max(est_hours_low, Decimal(0)), max_hours)


def price_bounds(
    ctx: PricingContext, pricing: PricingConfig, est_hours_low: Decimal
) -> PriceBounds:
    """Floor and ceiling in the project currency. The floor wins: a conflict is an error."""
    ceiling = _round_down(ctx.budget_max * Decimal(str(pricing.max_over_budget_ratio)))
    if ctx.project_type is ProjectType.HOURLY:
        floor_usd = pricing.min_hourly_rate_usd
    else:
        hours = clamp_hours(est_hours_low, ctx, pricing)
        floor_usd = max(pricing.min_fixed_price_usd, hours * pricing.min_hourly_rate_usd)
    floor = _round_up(ctx.from_usd(floor_usd))
    if floor > ceiling:
        raise FloorAboveCeilingError(
            f"floor {floor} {ctx.currency} is above ceiling {ceiling} {ctx.currency}"
        )
    return PriceBounds(floor=floor, ceiling=ceiling)


def apply_policy(
    suggested_amount: Decimal,
    ctx: PricingContext,
    pricing: PricingConfig,
    est_hours_low: Decimal,
) -> PolicyResult:
    """Clamp an LLM suggested amount into ``[floor, ceiling]`` and record why."""
    if not suggested_amount.is_finite() or suggested_amount <= 0:
        raise ValueError("suggested amount must be a positive finite number")
    bounds = price_bounds(ctx, pricing, est_hours_low)
    amount = suggested_amount.quantize(CENT, rounding=ROUND_HALF_UP)
    adjustments: list[str] = []
    if amount < bounds.floor:
        adjustments.append(f"raised_to_floor:{amount}->{bounds.floor}")
        amount = bounds.floor
    elif amount > bounds.ceiling:
        adjustments.append(f"lowered_to_ceiling:{amount}->{bounds.ceiling}")
        amount = bounds.ceiling
    return PolicyResult(amount=amount, bounds=bounds, adjustments=tuple(adjustments))


def check_owner_price(
    amount: Decimal, ctx: PricingContext, pricing: PricingConfig, est_hours_low: Decimal
) -> OwnerPriceVerdict:
    """Judge a price the owner typed. Never silently changes it."""
    if not amount.is_finite() or amount <= 0 or amount != amount.quantize(CENT):
        raise ValueError("owner price must be positive with at most two decimals")
    bounds = price_bounds(ctx, pricing, est_hours_low)
    if amount < bounds.floor:
        if pricing.owner_below_floor == "confirm":
            return OwnerPriceVerdict.CONFIRM_BELOW_FLOOR
        return OwnerPriceVerdict.REFUSE_BELOW_FLOOR
    if amount > bounds.ceiling:
        if pricing.owner_above_ceiling == "confirm":
            return OwnerPriceVerdict.CONFIRM_ABOVE_CEILING
        return OwnerPriceVerdict.REFUSE_ABOVE_CEILING
    return OwnerPriceVerdict.ACCEPT


def validate_period(period_days: int) -> int:
    if not MIN_PERIOD_DAYS <= period_days <= MAX_PERIOD_DAYS:
        raise ValueError(f"period must be {MIN_PERIOD_DAYS} to {MAX_PERIOD_DAYS} days")
    return period_days
