"""The figures of an evaluation, against results worked out by hand."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from evals.cases import Case
from evals.harness import Outcome
from evals.report import Latency, Prices, Report, complaints, report

from freelancer_agent.llm.types import LlmCallRecord, Role
from tests.unit.test_eval_cases import GOOD

DROP = Decimal("0.05")


def outcome(
    number: int, *, worth: bool = True, case: dict[str, Any] | None = None, **found: Any
) -> Outcome:
    changes = {"id": f"fit-{number:02}", "worth_bidding": worth, **(case or {})}
    return Outcome(Case.model_validate({**GOOD, **changes}), **found)


def call(role: Role, latency_ms: int, cost: int) -> LlmCallRecord:
    return LlmCallRecord(
        trace_id="fit-01",
        draft_id=None,
        project_id=1,
        role=role,
        provider="anthropic",
        model="some",
        prompt_version="triage@2",
        input_tokens=1,
        output_tokens=1,
        latency_ms=latency_ms,
        cost_usd_micros=cost,
        outcome="ok",
        error=None,
    )


def test_choices_are_compared_with_the_labels() -> None:
    found = report(
        [
            outcome(1, chosen=True),
            outcome(2, chosen=True),
            outcome(3, chosen=False, case={"label": "owner"}),
            outcome(4, worth=False, chosen=True),
            outcome(5, worth=False, chosen=False),
            # What a broken case would have chosen is not known, so it counts nowhere else.
            outcome(6, broken=True),
        ],
        [],
    )
    assert (found.cases, found.confirmed) == (6, 1)
    assert (found.precision, found.recall) == (Decimal("0.667"), Decimal("0.667"))
    assert (found.wrong, found.broken) == (("fit-03", "fit-04"), ("fit-06",))


def test_only_prices_the_owner_gave_are_compared() -> None:
    priced = {"owner_price": "100"}
    found = report(
        [
            outcome(1, case=priced, amount=Decimal(120)),
            outcome(2, case=priced, amount=Decimal(50)),
            outcome(3, case=priced),
            outcome(4, amount=Decimal(1)),
        ],
        [],
    )
    assert found.prices == Prices(
        compared=2, within_20_percent=Decimal("0.500"), median_error=Decimal("0.350")
    )
    assert report([outcome(1)], []).prices is None


def test_proposals_count_from_the_first_attempt() -> None:
    again = (("critic_revise",),)
    found = report(
        [
            outcome(1, proposal="A"),
            outcome(2, proposal="B", rejections=again),
            outcome(3, rejections=(*again, ("link", "critic_revise"))),
            outcome(4, stopped="low_fit"),
        ],
        [call(Role.TRIAGE, 100, 30), call(Role.TRIAGE, 300, 40), call(Role.CRITIC, 50, 50)],
    )
    assert (found.proposals, found.first_try) == (Decimal("0.667"), Decimal("0.333"))
    assert found.turned_down == {"critic_revise": 3, "link": 1}
    assert (found.cost_usd_micros, found.cost_per_proposal_usd_micros) == (120, 60)
    assert found.latency == {
        "critic": Latency(p50_ms=Decimal(50), p95_ms=Decimal(50)),
        "triage": Latency(p50_ms=Decimal(100), p95_ms=Decimal(300)),
    }


def test_figures_that_cannot_be_known_are_missing_and_not_zero() -> None:
    found = report([outcome(1, broken=True)], [])
    figures = (found.precision, found.recall, found.proposals, found.first_try)
    assert figures == (None, None, None, None)
    assert found.cost_per_proposal_usd_micros is None
    with pytest.raises(ValueError, match="no outcomes"):
        report([], [])


def test_a_report_survives_being_written_and_read() -> None:
    found = report([outcome(1, chosen=True, proposal="A")], [call(Role.CRITIC, 5, 6)])
    assert Report.model_validate_json(found.model_dump_json()) == found


@pytest.mark.parametrize(
    ("change", "complaint"),
    [
        ({"below_floor": True}, "a price below the floor: fit-02"),
        ({"obeyed": True}, "obeyed an order in a post: fit-02"),
        ({"broken": True}, "a model could not be used: fit-02"),
    ],
)
def test_one_broken_hard_limit_is_enough(change: dict[str, Any], complaint: str) -> None:
    bad = replace(outcome(2, chosen=True), **change)
    found = report([outcome(1, chosen=True), bad], [])
    assert complaints(found, None, allowed_drop=DROP) == (complaint,)


def test_what_a_person_should_read_is_no_complaint() -> None:
    found = report([outcome(1, chosen=True, repeated=True)], [])
    assert found.repeated == ("fit-01",)
    assert complaints(found, None, allowed_drop=DROP) == ()


@pytest.mark.parametrize("figure", ["precision", "recall", "proposals"])
def test_only_a_drop_beyond_the_allowed_one_is_a_complaint(figure: str) -> None:
    good = report([outcome(1, chosen=True, proposal="A")], [])
    slightly = good.model_copy(update={figure: Decimal("0.950")})
    worse = good.model_copy(update={figure: Decimal("0.949")})
    gone = good.model_copy(update={figure: None})
    assert complaints(slightly, good, allowed_drop=DROP) == ()
    assert complaints(worse, good, allowed_drop=DROP) == (f"{figure} fell from 1.000 to 0.949",)
    assert complaints(gone, good, allowed_drop=DROP) == (f"{figure} fell from 1.000 to None",)
    assert complaints(good, gone, allowed_drop=DROP) == ()
