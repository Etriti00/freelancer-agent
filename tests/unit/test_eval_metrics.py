"""The evaluation metrics, against values worked out by hand."""

from __future__ import annotations

from decimal import Decimal

import pytest

from evals.metrics import (
    Confusion,
    absolute_errors,
    cohen_kappa,
    confusion,
    median,
    percentile,
    rate,
    share_within,
)

T, F = True, False


def test_confusion_counts_each_outcome() -> None:
    expected = [T, T, T, F, F, F, F, T, F, F]
    actual = [T, T, F, T, F, F, F, T, F, F]
    assert confusion(expected, actual) == Confusion(3, 1, 1, 5)


def test_precision_recall_and_f1() -> None:
    counts = Confusion(true_positive=3, false_positive=1, false_negative=3, true_negative=0)
    assert counts.precision == Decimal("0.75")
    assert counts.recall == Decimal("0.5")
    assert counts.f1 == Decimal("0.6")


def test_undefined_figures_are_none() -> None:
    nothing_flagged = Confusion(0, 0, 2, 2)
    assert (nothing_flagged.precision, nothing_flagged.recall) == (None, 0)
    assert nothing_flagged.f1 is None
    nothing_to_find = Confusion(0, 2, 0, 2)
    assert (nothing_to_find.precision, nothing_to_find.recall) == (0, None)
    assert nothing_to_find.f1 is None


def test_a_model_that_is_always_wrong_scores_zero() -> None:
    assert Confusion(0, 2, 2, 0).f1 == 0


@pytest.mark.parametrize("position", range(4))
def test_counts_cannot_be_negative(position: int) -> None:
    counts = [0, 0, 0, 0]
    counts[position] = -1
    with pytest.raises(ValueError, match="negative"):
        Confusion(*counts)


@pytest.mark.parametrize(
    ("percent", "expected"), [(1, 1), (20, 1), (21, 2), (50, 3), (95, 5), (100, 5)]
)
def test_percentile_takes_the_nearest_rank(percent: int, expected: int) -> None:
    values = [Decimal(value) for value in (5, 3, 1, 4, 2)]
    assert percentile(values, percent) == expected


def test_percentile_of_one_value() -> None:
    assert percentile([Decimal(7)], 1) == percentile([Decimal(7)], 100) == 7


@pytest.mark.parametrize("percent", [0, 101])
def test_percentile_refuses_other_ranks(percent: int) -> None:
    with pytest.raises(ValueError, match="between 1 and 100"):
        percentile([Decimal(1)], percent)


def test_kappa_corrects_for_chance() -> None:
    # 7 of 10 agree; chance agreement is 0.5 * 0.6 + 0.5 * 0.4 = 0.5.
    first = [T, T, T, T, T, F, F, F, F, F]
    second = [T, T, T, T, F, T, T, F, F, F]
    assert cohen_kappa(first, second) == Decimal("0.4")


def test_kappa_limits() -> None:
    assert cohen_kappa([T, F], [T, F]) == 1
    assert cohen_kappa([T, F], [F, T]) == -1
    assert cohen_kappa([T, T], [T, T]) is None


def test_rate() -> None:
    assert rate(1, 4) == Decimal("0.25")
    assert (rate(0, 3), rate(3, 3)) == (0, 1)
    for hits, total in ((-1, 3), (4, 3), (0, 0), (0, -1)):
        with pytest.raises(ValueError, match="must be"):
            rate(hits, total)


def test_empty_or_uneven_input_is_refused() -> None:
    for pair in (confusion, cohen_kappa):
        with pytest.raises(ValueError, match="empty"):
            pair([], [])
        with pytest.raises(ValueError, match="same length"):
            pair([T], [T, F])
    with pytest.raises(ValueError, match="empty"):
        percentile([], 50)


def test_a_price_error_is_a_share_of_the_price_of_the_owner() -> None:
    prices = [
        (Decimal(100), Decimal(120)),
        (Decimal(200), Decimal(150)),
        (Decimal(80), Decimal(80)),
    ]
    assert absolute_errors(prices) == [Decimal("0.2"), Decimal("0.25"), Decimal(0)]


@pytest.mark.parametrize("pair", [(0, 5), (5, 0), (-1, 5)])
def test_a_price_that_cannot_be_is_refused(pair: tuple[int, int]) -> None:
    with pytest.raises(ValueError, match="above 0"):
        absolute_errors([(Decimal(pair[0]), Decimal(pair[1]))])


def test_the_limit_itself_still_counts() -> None:
    errors = [Decimal("0.2"), Decimal("0.21"), Decimal(0), Decimal(1)]
    assert share_within(errors, Decimal("0.2")) == Decimal("0.5")


@pytest.mark.parametrize(
    ("values", "expected"), [([3], "3"), ([9, 1, 4], "4"), ([10, 1, 4, 3], "3.5")]
)
def test_the_median_is_in_the_middle(values: list[int], expected: str) -> None:
    assert median([Decimal(value) for value in values]) == Decimal(expected)


def test_no_prices_are_an_error() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        absolute_errors([])
    with pytest.raises(ValueError, match="must not be empty"):
        median([])
    with pytest.raises(ValueError, match="must be positive"):
        share_within([], Decimal("0.2"))
