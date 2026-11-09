from __future__ import annotations

from decimal import Decimal

import pytest

from freelancer_agent.domain.pricing_policy import (
    FloorAboveCeilingError,
    OwnerPriceVerdict,
    PricingContext,
    ProjectType,
    apply_policy,
    check_owner_price,
    price_bounds,
    validate_period,
)
from tests.fixtures.config_factory import make_config

PRICING = make_config().pricing  # 25 USD per hour, 30 USD fixed, ratio 1.5
D = Decimal


def fixed_usd(budget_min: str = "30", budget_max: str = "250") -> PricingContext:
    return PricingContext(ProjectType.FIXED, "USD", D(1), D(budget_min), D(budget_max))


def hourly_usd(budget_min: str, budget_max: str) -> PricingContext:
    return PricingContext(ProjectType.HOURLY, "USD", D(1), D(budget_min), D(budget_max))


class TestBounds:
    def test_fixed_floor_uses_estimated_hours_at_minimum_rate(self) -> None:
        bounds = price_bounds(fixed_usd(), PRICING, est_hours_low=D(4))
        assert bounds.floor == D("100.00")  # 4 h * 25 USD beats the 30 USD minimum
        assert bounds.ceiling == D("375.00")  # 250 * 1.5

    def test_fixed_floor_never_below_minimum_fixed_price(self) -> None:
        assert price_bounds(fixed_usd(), PRICING, est_hours_low=D("0.5")).floor == D("30.00")

    def test_negative_hours_estimate_is_treated_as_zero(self) -> None:
        assert price_bounds(fixed_usd(), PRICING, est_hours_low=D(-50)).floor == D("30.00")

    def test_injected_huge_estimate_cannot_push_floor_past_ceiling(self) -> None:
        bounds = price_bounds(fixed_usd(), PRICING, est_hours_low=D(100000))
        assert bounds.floor == bounds.ceiling == D("375.00")

    def test_floor_converts_from_usd_and_rounds_up(self) -> None:
        inr = PricingContext(ProjectType.FIXED, "INR", D("0.010669"), D(1500), D(12500))
        bounds = price_bounds(inr, PRICING, est_hours_low=D(0))
        assert bounds.floor == D("2811.89")  # 30 / 0.010669 = 2811.8849, rounded up
        assert bounds.ceiling == D("18750.00")

    def test_hourly_floor_is_the_minimum_rate(self) -> None:
        bounds = price_bounds(hourly_usd("15", "30"), PRICING, est_hours_low=D(400))
        assert bounds.floor == D("25.00")
        assert bounds.ceiling == D("45.00")

    def test_floor_above_ceiling_is_an_error_not_a_cheap_bid(self) -> None:
        with pytest.raises(FloorAboveCeilingError):
            price_bounds(fixed_usd("10", "15"), PRICING, est_hours_low=D(0))  # ceiling 22.50

    def test_hourly_floor_above_ceiling_is_an_error(self) -> None:
        with pytest.raises(FloorAboveCeilingError):
            price_bounds(hourly_usd("8", "15"), PRICING, est_hours_low=D(0))  # ceiling 22.50


class TestApplyPolicy:
    def test_suggestion_inside_bounds_is_kept(self) -> None:
        result = apply_policy(D(200), fixed_usd(), PRICING, est_hours_low=D(4))
        assert result.amount == D("200.00")
        assert result.adjustments == ()

    def test_suggestion_below_floor_is_raised_and_recorded(self) -> None:
        result = apply_policy(D(80), fixed_usd(), PRICING, est_hours_low=D(4))
        assert result.amount == D("100.00")
        assert result.adjustments == ("raised_to_floor:80.00->100.00",)

    def test_suggestion_above_ceiling_is_lowered_and_recorded(self) -> None:
        result = apply_policy(D(900), fixed_usd(), PRICING, est_hours_low=D(4))
        assert result.amount == D("375.00")
        assert result.adjustments == ("lowered_to_ceiling:900.00->375.00",)

    def test_amount_is_rounded_half_up_to_cents(self) -> None:
        assert apply_policy(D("150.005"), fixed_usd(), PRICING, D(4)).amount == D("150.01")

    @pytest.mark.parametrize("bad", [D(0), D(-5), D("NaN"), D("Infinity")])
    def test_invalid_suggestion_is_rejected(self, bad: Decimal) -> None:
        with pytest.raises(ValueError, match="positive finite"):
            apply_policy(bad, fixed_usd(), PRICING, est_hours_low=D(4))


class TestOwnerPrice:
    def test_price_inside_bounds_is_accepted(self) -> None:
        verdict = check_owner_price(D(150), fixed_usd(), PRICING, est_hours_low=D(4))
        assert verdict is OwnerPriceVerdict.ACCEPT

    def test_below_floor_is_refused_by_default(self) -> None:
        verdict = check_owner_price(D(50), fixed_usd(), PRICING, est_hours_low=D(4))
        assert verdict is OwnerPriceVerdict.REFUSE_BELOW_FLOOR

    def test_below_floor_asks_for_confirmation_when_configured(self) -> None:
        pricing = make_config(pricing={"owner_below_floor": "confirm"}).pricing
        verdict = check_owner_price(D(50), fixed_usd(), pricing, est_hours_low=D(4))
        assert verdict is OwnerPriceVerdict.CONFIRM_BELOW_FLOOR

    def test_above_ceiling_is_refused_by_default(self) -> None:
        verdict = check_owner_price(D(400), fixed_usd(), PRICING, est_hours_low=D(4))
        assert verdict is OwnerPriceVerdict.REFUSE_ABOVE_CEILING

    def test_above_ceiling_asks_for_confirmation_when_configured(self) -> None:
        pricing = make_config(pricing={"owner_above_ceiling": "confirm"}).pricing
        verdict = check_owner_price(D(400), fixed_usd(), pricing, est_hours_low=D(4))
        assert verdict is OwnerPriceVerdict.CONFIRM_ABOVE_CEILING

    def test_exact_bounds_are_accepted(self) -> None:
        for amount in (D("100.00"), D("375.00")):
            verdict = check_owner_price(amount, fixed_usd(), PRICING, est_hours_low=D(4))
            assert verdict is OwnerPriceVerdict.ACCEPT

    @pytest.mark.parametrize("bad", [D("99.999"), D(0), D("NaN")])
    def test_malformed_owner_price_is_rejected(self, bad: Decimal) -> None:
        with pytest.raises(ValueError, match="two decimals"):
            check_owner_price(bad, fixed_usd(), PRICING, est_hours_low=D(4))


class TestContextAndPeriod:
    @pytest.mark.parametrize(
        ("rate", "low", "high"),
        [(D(0), D(1), D(2)), (D("NaN"), D(1), D(2)), (D(1), D(5), D(2)), (D(1), D(0), D(0))],
    )
    def test_invalid_context_is_rejected(self, rate: Decimal, low: Decimal, high: Decimal) -> None:
        with pytest.raises(ValueError, match="must"):
            PricingContext(ProjectType.FIXED, "USD", rate, low, high)

    @pytest.mark.parametrize("days", [1, 7, 365])
    def test_valid_periods_pass(self, days: int) -> None:
        assert validate_period(days) == days

    @pytest.mark.parametrize("days", [0, -1, 366])
    def test_out_of_range_periods_fail(self, days: int) -> None:
        with pytest.raises(ValueError, match="period must be"):
            validate_period(days)
