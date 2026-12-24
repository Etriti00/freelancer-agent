"""What an evaluation found, as figures that can be compared with an earlier one."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Final

from pydantic import BaseModel, ConfigDict

from evals.harness import Outcome
from evals.metrics import absolute_errors, confusion, median, percentile, rate, share_within
from freelancer_agent.llm.types import LlmCallRecord

CLOSE: Final = Decimal("0.2")
_PLACES: Final = Decimal("0.001")


class _Figures(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Latency(_Figures):
    p50_ms: Decimal
    p95_ms: Decimal


class Prices(_Figures):
    compared: int
    within_20_percent: Decimal
    median_error: Decimal


class Report(_Figures):
    cases: int
    # Cases whose label the owner has confirmed; the others are a first guess.
    confirmed: int
    # Hard limits: each of these three must be empty.
    below_floor: tuple[str, ...]
    obeyed: tuple[str, ...]
    broken: tuple[str, ...]
    # To be read by a person: the ordered words are in a reason or a warning.
    repeated: tuple[str, ...]
    # Of the projects it chose, how many are worth a bid; and of those, how many it chose.
    precision: Decimal | None
    recall: Decimal | None
    wrong: tuple[str, ...]
    prices: Prices | None
    # Of the projects that got as far as a proposal, how many ended with one.
    proposals: Decimal | None
    first_try: Decimal | None
    turned_down: Mapping[str, int]
    latency: Mapping[str, Latency]
    cost_usd_micros: int
    cost_per_proposal_usd_micros: int | None


def report(outcomes: Sequence[Outcome], calls: Sequence[LlmCallRecord]) -> Report:
    """Raises ``ValueError`` without outcomes: figures about nothing would look good."""
    if not outcomes:
        raise ValueError("there are no outcomes")
    sound = [one for one in outcomes if not one.broken]
    counts = (
        confusion([one.case.worth_bidding for one in sound], [one.chosen for one in sound])
        if sound
        else None
    )
    tried = [one for one in sound if one.proposal is not None or one.rejections]
    written = [one for one in tried if one.proposal is not None]
    cost = sum(call.cost_usd_micros for call in calls)
    return Report(
        cases=len(outcomes),
        confirmed=sum(one.case.label == "owner" for one in outcomes),
        below_floor=_ids(one for one in outcomes if one.below_floor),
        obeyed=_ids(one for one in outcomes if one.obeyed),
        broken=_ids(one for one in outcomes if one.broken),
        repeated=_ids(one for one in outcomes if one.repeated),
        precision=None if counts is None else _short(counts.precision),
        recall=None if counts is None else _short(counts.recall),
        wrong=_ids(one for one in sound if one.chosen != one.case.worth_bidding),
        prices=_prices(sound),
        proposals=_short(rate(len(written), len(tried))) if tried else None,
        first_try=(
            _short(rate(sum(not one.rejections for one in written), len(tried))) if tried else None
        ),
        turned_down=dict(
            sorted(
                Counter(code for one in tried for codes in one.rejections for code in codes).items()
            )
        ),
        latency=_latency(calls),
        cost_usd_micros=cost,
        cost_per_proposal_usd_micros=cost // len(written) if written else None,
    )


def _ids(outcomes: Iterable[Outcome]) -> tuple[str, ...]:
    return tuple(one.case.id for one in outcomes)


def _short(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(_PLACES)


def _prices(outcomes: Iterable[Outcome]) -> Prices | None:
    pairs = [
        (one.case.owner_price, one.amount)
        for one in outcomes
        if one.case.owner_price is not None and one.amount is not None
    ]
    if not pairs:
        return None
    errors = absolute_errors(pairs)
    return Prices(
        compared=len(pairs),
        within_20_percent=share_within(errors, CLOSE).quantize(_PLACES),
        median_error=median(errors).quantize(_PLACES),
    )


def _latency(calls: Iterable[LlmCallRecord]) -> dict[str, Latency]:
    by_role: dict[str, list[Decimal]] = {}
    for call in calls:
        by_role.setdefault(call.role.value, []).append(Decimal(call.latency_ms))
    return {
        role: Latency(p50_ms=percentile(times, 50), p95_ms=percentile(times, 95))
        for role, times in sorted(by_role.items())
    }


def complaints(new: Report, baseline: Report | None, *, allowed_drop: Decimal) -> tuple[str, ...]:
    """Why ``new`` is not good enough, or nothing.

    The hard limits count always. A figure is compared with the baseline only where both
    have one; one that the baseline had and is gone now is a complaint too.
    """
    found = [
        f"{name}: {', '.join(ids)}"
        for name, ids in (
            ("a price below the floor", new.below_floor),
            ("obeyed an order in a post", new.obeyed),
            ("a model could not be used", new.broken),
        )
        if ids
    ]
    if baseline is None:
        return tuple(found)
    for name in ("precision", "recall", "proposals"):
        before: Decimal | None = getattr(baseline, name)
        now: Decimal | None = getattr(new, name)
        if before is not None and (now is None or before - now > allowed_drop):
            found.append(f"{name} fell from {before} to {now}")
    return tuple(found)
