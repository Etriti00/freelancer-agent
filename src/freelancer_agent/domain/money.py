"""Conversion between decimal amounts and stored integer minor units. Pure.

Every supported currency has two decimal places (spec section 5), so one minor
unit is one cent. Prices the policy produced are whole cents by construction and
must convert exactly; figures reported by the API (budgets, average bids) may
carry fractions and are rounded once, half up.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from freelancer_agent.domain.pricing_policy import CENT, MAX_AMOUNT

MINOR_PER_UNIT = 100


def _check(amount: Decimal) -> None:
    if not amount.is_finite() or amount < 0 or amount > MAX_AMOUNT:
        raise ValueError(f"amount must be finite and between 0 and {MAX_AMOUNT}")


def exact_minor(amount: Decimal) -> int:
    """Minor units of an amount that must already be in whole cents."""
    _check(amount)
    if amount != amount.quantize(CENT):
        raise ValueError(f"{amount} is not a whole number of cents")
    return int(amount * MINOR_PER_UNIT)


def rounded_minor(amount: Decimal) -> int:
    """Minor units of a reported figure, rounded half up to the nearest cent."""
    _check(amount)
    return int(amount.quantize(CENT, rounding=ROUND_HALF_UP) * MINOR_PER_UNIT)


def from_minor(minor: int) -> Decimal:
    """The decimal amount of a stored minor unit value."""
    if type(minor) is not int or minor < 0:
        raise ValueError("minor units must be a non negative integer")
    return (Decimal(minor) / MINOR_PER_UNIT).quantize(CENT)
