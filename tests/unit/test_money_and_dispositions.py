from __future__ import annotations

from decimal import Decimal

import pytest

from freelancer_agent.domain.dispositions import (
    TERMINAL_DISPOSITIONS,
    Disposition,
    runner_may_draft,
)
from freelancer_agent.domain.money import (
    MAX_REPORTED_AMOUNT,
    MAX_STORED_MINOR,
    exact_minor,
    from_minor,
    rounded_minor,
)
from freelancer_agent.domain.pricing_policy import MAX_AMOUNT

D = Decimal


class TestExactMinor:
    @pytest.mark.parametrize(
        ("amount", "minor"),
        [(D("0"), 0), (D("12.34"), 1234), (D("12.3"), 1230), (D(7), 700), (MAX_AMOUNT, 10**9)],
    )
    def test_whole_cents_convert_exactly(self, amount: D, minor: int) -> None:
        assert exact_minor(amount) == minor

    @pytest.mark.parametrize(
        "amount", [D("12.345"), D("-1"), D("NaN"), D("Infinity"), MAX_AMOUNT + D("0.01")]
    )
    def test_anything_else_is_refused(self, amount: D) -> None:
        with pytest.raises(ValueError, match=r"amount must be|whole number of cents"):
            exact_minor(amount)


class TestRoundedMinor:
    @pytest.mark.parametrize(
        ("amount", "minor"),
        [
            (D("1050.005"), 105001),
            (D("1050.004"), 105000),
            (D("0.004"), 0),
            (D("99.995"), 10000),
            # Reported budgets in small unit currencies exceed the bid price cap.
            (D("25000000.5"), 2_500_000_050),
        ],
    )
    def test_reported_figures_round_half_up_once(self, amount: D, minor: int) -> None:
        assert rounded_minor(amount) == minor

    @pytest.mark.parametrize("amount", [D("-0.01"), D("NaN"), MAX_REPORTED_AMOUNT + 1])
    def test_impossible_figures_are_refused(self, amount: D) -> None:
        with pytest.raises(ValueError, match="amount must be"):
            rounded_minor(amount)


def test_the_largest_reported_amount_fits_a_bigint() -> None:
    assert rounded_minor(MAX_REPORTED_AMOUNT) <= MAX_STORED_MINOR


class TestFromMinor:
    def test_round_trips_with_exact_minor(self) -> None:
        for minor in (0, 1, 99, 1234, 10**9):
            assert exact_minor(from_minor(minor)) == minor

    @pytest.mark.parametrize("minor", [-1, True, 1.5])
    def test_only_non_negative_integers_are_accepted(self, minor: object) -> None:
        with pytest.raises(ValueError, match="minor units"):
            from_minor(minor)  # type: ignore[arg-type]  # deliberately wrong types


class TestDispositions:
    def test_only_new_and_drafted_are_not_terminal(self) -> None:
        assert set(Disposition) - TERMINAL_DISPOSITIONS == {Disposition.NEW, Disposition.DRAFTED}

    @pytest.mark.parametrize("disposition", [None, Disposition.NEW])
    def test_the_runner_drafts_unseen_and_new_projects(
        self, disposition: Disposition | None
    ) -> None:
        assert runner_may_draft(disposition)

    @pytest.mark.parametrize("disposition", [d for d in Disposition if d is not Disposition.NEW])
    def test_the_runner_never_drafts_a_project_twice(self, disposition: Disposition) -> None:
        assert not runner_may_draft(disposition)
