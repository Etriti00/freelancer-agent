"""Deterministic price policy around an LLM suggestion (ADR 0006).

Pure functions only. Amounts are ``Decimal`` in the project's currency, in major
units with cent precision (only currencies with two minor digits are supported,
see ``discovery.supported_currencies``). Floors are configured in USD and
converted with the project's Freelancer ``currency.exchange_rate``, which is USD
per one unit of the project currency (checked live on 2026-11-09: INR 0.0107,
GBP 1.34).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from enum import StrEnum

from freelancer_agent.config import PricingConfig

CENT = Decimal("0.01")
MIN_PERIOD_DAYS = 1
MAX_PERIOD_DAYS = 365
# Sanity bounds that keep Decimal arithmetic far from its precision limit.
MAX_AMOUNT = Decimal(10_000_000)
MAX_HOURS = Decimal(10_000)
# Real rates span roughly 0.0001 (weakest currencies) to 5 USD per unit.
MIN_USD_PER_UNIT = Decimal("0.000001")
MAX_USD_PER_UNIT = Decimal(1000)


class ProjectType(StrEnum):
    FIXED = "fixed"
    HOURLY = "hourly"


class FloorAboveCeilingError(ValueError):
    """No price can satisfy both the owner's minimum and the over budget ceiling."""


@dataclass(frozen=True, slots=True)
class PricingContext:
    """What the policy needs to know about a project. Hourly budgets are hourly rates."""

    project_type: ProjectType
    currency: str
    usd_per_unit: Decimal
    budget_min: Decimal
    budget_max: Decimal

    def __post_init__(self) -> None:
        if not self.usd_per_unit.is_finite() or not (
            MIN_USD_PER_UNIT <= self.usd_per_unit <= MAX_USD_PER_UNIT
        ):
            raise ValueError("usd_per_unit must be a plausible positive finite number")
        if not (self.budget_min.is_finite() and self.budget_max.is_finite()):
            raise ValueError("budget must be finite")
        if not (Decimal(0) <= self.budget_min <= self.budget_max <= MAX_AMOUNT):
            raise ValueError("budget must satisfy 0 <= budget_min <= budget_max <= MAX_AMOUNT")
        if self.budget_max <= 0:
            raise ValueError("budget_max must be positive")

    def to_usd(self, amount: Decimal) -> Decimal:
        return amount * self.usd_per_unit

    def from_usd(self, usd: Decimal) -> Decimal:
        return usd / self.usd_per_unit


@dataclass(frozen=True, slots=True)
class PriceBounds:
    """Inclusive bounds in the project currency; ``floor <= ceiling`` always holds."""

    floor: Decimal
    ceiling: Decimal
    hours_used: Decimal


@dataclass(frozen=True, slots=True)
class PolicyResult:
    """Everything needed to audit and later re-check the price (ADR 0006)."""

    amount: Decimal
    currency: str
    usd_per_unit: Decimal
    bounds: PriceBounds
    adjustments: tuple[str, ...]


class OwnerPriceVerdict(StrEnum):
    ACCEPT = "accept"
    REFUSE_BELOW_FLOOR = "refuse_below_floor"
    REFUSE_ABOVE_CEILING = "refuse_above_ceiling"


def _round_up(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_CEILING)


def _round_down(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_FLOOR)


def _ratio(pricing: PricingConfig) -> Decimal:
    # str() keeps the decimal as written in config (1.1 stays 1.1, no float tail).
    return Decimal(str(pricing.max_over_budget_ratio))


def _validate_amount(amount: Decimal, what: str) -> None:
    if not amount.is_finite() or amount <= 0 or amount > MAX_AMOUNT:
        raise ValueError(f"{what} must be a positive finite number up to {MAX_AMOUNT}")


def price_bounds(
    ctx: PricingContext, pricing: PricingConfig, est_hours_low: Decimal
) -> PriceBounds:
    """Floor and ceiling in the project currency.

    Both are computed in the project currency and rounded once, so the only way the
    floor can exceed the ceiling is the owner's fixed minimum (or hourly minimum)
    itself being above the ceiling. That raises; the LLM hours estimate can raise
    the floor up to the ceiling but never past it, and never lower it below the
    configured minimum.
    """
    if not est_hours_low.is_finite():
        raise ValueError("est_hours_low must be finite")
    # Capped, since the ratio can lift a large budget over what any bid may have.
    ceiling = _round_down(min(ctx.budget_max * _ratio(pricing), MAX_AMOUNT))
    if ctx.project_type is ProjectType.HOURLY:
        base = _round_up(ctx.from_usd(pricing.min_hourly_rate_usd))
        hours = Decimal(0)
        floor = base
    else:
        base = _round_up(ctx.from_usd(pricing.min_fixed_price_usd))
        hours = min(max(est_hours_low, Decimal(0)), MAX_HOURS)
        by_hours = _round_up(ctx.from_usd(hours * pricing.min_hourly_rate_usd))
        floor = max(base, min(by_hours, ceiling))
    if floor > ceiling:
        raise FloorAboveCeilingError(
            f"floor {floor} {ctx.currency} is above ceiling {ceiling} {ctx.currency}"
        )
    return PriceBounds(floor=floor, ceiling=ceiling, hours_used=hours)


def apply_policy(
    suggested_amount: Decimal,
    ctx: PricingContext,
    pricing: PricingConfig,
    est_hours_low: Decimal,
) -> PolicyResult:
    """Clamp an LLM suggested amount into ``[floor, ceiling]`` and record why."""
    _validate_amount(suggested_amount, "suggested amount")
    bounds = price_bounds(ctx, pricing, est_hours_low)
    adjustments: list[str] = []
    # The suggestion is logged in cents: its decimal places are unbounded, and the
    # adjustment is stored in audit details, which hold short codes only.
    logged = suggested_amount.quantize(CENT, rounding=ROUND_HALF_UP)
    if suggested_amount < bounds.floor:
        amount = bounds.floor
        adjustments.append(f"raised_to_floor:{logged}->{bounds.floor}")
    elif suggested_amount > bounds.ceiling:
        amount = bounds.ceiling
        adjustments.append(f"lowered_to_ceiling:{logged}->{bounds.ceiling}")
    else:
        # Bounds are whole cents, so rounding a value inside them stays inside them.
        amount = suggested_amount.quantize(CENT, rounding=ROUND_HALF_UP)
    return PolicyResult(
        amount=amount,
        currency=ctx.currency,
        usd_per_unit=ctx.usd_per_unit,
        bounds=bounds,
        adjustments=tuple(adjustments),
    )


def check_owner_price(amount: Decimal, floor: Decimal, ceiling: Decimal) -> OwnerPriceVerdict:
    """Judge a price by the limits stored with its draft: refused outside them, never
    silently changed. The laptop may have stored any limits, so what can be no price at
    all is refused whatever they say."""
    if not amount.is_finite():
        raise ValueError("a price must be finite")
    if amount > min(ceiling, MAX_AMOUNT):
        return OwnerPriceVerdict.REFUSE_ABOVE_CEILING
    if amount != amount.quantize(CENT):
        raise ValueError("a price must have at most two decimals")
    if amount <= 0 or amount < floor:
        return OwnerPriceVerdict.REFUSE_BELOW_FLOOR
    return OwnerPriceVerdict.ACCEPT


def may_still_send(  # noqa: PLR0913
    amount: Decimal,
    *,
    currency: str,
    floor: Decimal,
    ceiling: Decimal,
    est_hours_low: Decimal,
    ctx: PricingContext,
    pricing: PricingConfig,
) -> bool:
    """Whether an approved price may be sent, judged by the project as it is now.

    The limits stored with the draft may come from the laptop, so they can only narrow
    what the project and the configuration allow. Hours that are no number allow nothing.
    """
    if currency != ctx.currency:
        return False
    try:
        now = price_bounds(ctx, pricing, est_hours_low)
    except ValueError:
        return False
    return max(floor, now.floor) <= amount <= min(ceiling, now.ceiling)


def validate_period(period_days: int) -> int:
    if not MIN_PERIOD_DAYS <= period_days <= MAX_PERIOD_DAYS:
        raise ValueError(f"period must be {MIN_PERIOD_DAYS} to {MAX_PERIOD_DAYS} days")
    return period_days
