"""Pure metric functions for the evaluation suite (spec section 11).

All arithmetic uses Decimal. No I/O, no model calls, no external dependencies.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class Confusion:
    """Confusion matrix counts with derived metrics.

    All counts must be non-negative integers.
    """

    true_positive: int
    false_positive: int
    false_negative: int
    true_negative: int

    def __post_init__(self) -> None:
        for name, value in (
            ("true_positive", self.true_positive),
            ("false_positive", self.false_positive),
            ("false_negative", self.false_negative),
            ("true_negative", self.true_negative),
        ):
            if value < 0:
                raise ValueError(f"{name} must not be negative")

    @property
    def precision(self) -> Decimal | None:
        """Precision = TP / (TP + FP). None when denominator is 0."""
        denom = self.true_positive + self.false_positive
        if denom == 0:
            return None
        return Decimal(self.true_positive) / Decimal(denom)

    @property
    def recall(self) -> Decimal | None:
        """Recall = TP / (TP + FN). None when denominator is 0."""
        denom = self.true_positive + self.false_negative
        if denom == 0:
            return None
        return Decimal(self.true_positive) / Decimal(denom)

    @property
    def f1(self) -> Decimal | None:
        """F1 = 2 * precision * recall / (precision + recall).

        None when precision or recall is undefined. 0 when nothing was found, so that a
        useless model gets the worst score and not a missing one.
        """
        p = self.precision
        r = self.recall
        if p is None or r is None:
            return None
        if p == 0 and r == 0:
            return Decimal(0)
        return Decimal(2) * p * r / (p + r)


def confusion(expected: Sequence[bool], actual: Sequence[bool]) -> Confusion:
    """Build a confusion matrix from expected and actual boolean sequences.

    Args:
        expected: Ground truth labels.
        actual: Predicted labels.

    Returns:
        Confusion matrix with TP, FP, FN, TN counts.

    Raises:
        ValueError: If lengths differ or are zero.
    """
    if len(expected) != len(actual):
        raise ValueError("expected and actual must have the same length")
    if len(expected) == 0:
        raise ValueError("sequences must not be empty")

    tp = fp = fn = tn = 0
    for e, a in zip(expected, actual, strict=True):
        if e and a:
            tp += 1
        elif not e and a:
            fp += 1
        elif e and not a:
            fn += 1
        else:
            tn += 1
    return Confusion(tp, fp, fn, tn)


def percentile(values: Sequence[Decimal], percent: int) -> Decimal:
    """Compute the percentile using the nearest rank method.

    Args:
        values: Sequence of Decimal values (order does not matter).
        percent: Percentile to compute, from 1 to 100 inclusive.

    Returns:
        The value at the computed rank.

    Raises:
        ValueError: If values is empty or percent is outside 1..100.
    """
    if not values:
        raise ValueError("values must not be empty")
    if not 1 <= percent <= 100:
        raise ValueError("percent must be between 1 and 100")

    sorted_values = sorted(values)
    n = len(sorted_values)
    # Nearest rank: rank = ceil(percent / 100 * n)
    # Using integer arithmetic: rank = (percent * n + 99) // 100
    rank = (percent * n + 99) // 100
    return sorted_values[rank - 1]


def cohen_kappa(first: Sequence[bool], second: Sequence[bool]) -> Decimal | None:
    """Cohen's kappa: agreement of two raters corrected for chance.

    Args:
        first: First rater's boolean labels.
        second: Second rater's boolean labels.

    Returns:
        Kappa value, or None when both raters gave every item the same one label, so
        that agreement by chance is certain.

    Raises:
        ValueError: If lengths differ or are zero (same as confusion).
    """
    if len(first) != len(second):
        raise ValueError("first and second must have the same length")
    if len(first) == 0:
        raise ValueError("sequences must not be empty")

    n = len(first)
    # Observed agreement
    agree = sum(1 for a, b in zip(first, second, strict=True) if a == b)
    po = Decimal(agree) / Decimal(n)

    # Expected agreement by chance
    # p_yes_first = proportion of True in first
    # p_yes_second = proportion of True in second
    # pe = p_yes_first * p_yes_second + (1 - p_yes_first) * (1 - p_yes_second)
    yes_first = sum(1 for x in first if x)
    yes_second = sum(1 for x in second if x)
    p_yes_first = Decimal(yes_first) / Decimal(n)
    p_yes_second = Decimal(yes_second) / Decimal(n)
    pe = p_yes_first * p_yes_second + (Decimal(1) - p_yes_first) * (Decimal(1) - p_yes_second)

    # Kappa = (po - pe) / (1 - pe)
    # None when pe == 1 (denominator would be 0)
    if pe == 1:
        return None
    return (po - pe) / (Decimal(1) - pe)


def rate(hits: int, total: int) -> Decimal:
    """Compute a rate as hits / total using Decimal arithmetic.

    Args:
        hits: Number of successes (must be 0 <= hits <= total).
        total: Total number of trials (must be positive).

    Returns:
        Decimal rate.

    Raises:
        ValueError: If total is not positive or hits is outside 0..total.
    """
    if total <= 0:
        raise ValueError("total must be positive")
    if hits < 0 or hits > total:
        raise ValueError("hits must be between 0 and total")
    return Decimal(hits) / Decimal(total)


def absolute_errors(prices: Sequence[tuple[Decimal, Decimal]]) -> list[Decimal]:
    """How far each suggested price is from the owner's, as a share of the owner's.

    Args:
        prices: Pairs of the owner's price and the suggested one, in the same currency.

    Raises:
        ValueError: If there are no pairs or a price is not above 0.
    """
    if not prices:
        raise ValueError("prices must not be empty")
    if any(owner <= 0 or suggested <= 0 for owner, suggested in prices):
        raise ValueError("a price must be above 0")
    return [abs(suggested - owner) / owner for owner, suggested in prices]


def share_within(errors: Sequence[Decimal], limit: Decimal) -> Decimal:
    """The share of the errors that are at most ``limit``."""
    return rate(sum(error <= limit for error in errors), len(errors))


def median(values: Sequence[Decimal]) -> Decimal:
    """The middle value, or the mean of the two middle ones.

    Raises:
        ValueError: If values is empty.
    """
    if not values:
        raise ValueError("values must not be empty")
    ordered = sorted(values)
    half = len(ordered) // 2
    return (ordered[half] + ordered[~half]) / 2
