"""The words around an edit: what is asked, and why an answer was refused."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest

from freelancer_agent.domain.owner_edits import (
    BidRevision,
    EditProblem,
    EditRefusal,
    edit_price,
)
from freelancer_agent.domain.proposal_checks import ProposalIssue
from freelancer_agent.telegram.prompts import MAX_EXAMPLE, Prompt, edit_prompt, refusal_text
from freelancer_agent.telegram.render import Action

NOW = BidRevision(4242, "d", 1, 120000, "USD", 3, "A client's words", 3000, 1000000000)


def test_the_price_question_says_what_is_possible() -> None:
    prompt = edit_prompt(Action.EDIT_PRICE, NOW)
    assert prompt.text == (
        "New price for project #4242?\n"
        "Now: 1200.00 USD in 3 days. Allowed: 30.00 to 10000000.00 USD.\n"
        "Reply with the price, and the days if they change too. For example: 1200.00 3"
    )
    assert "in 1 day." in edit_prompt(Action.EDIT_PRICE, replace(NOW, period_days=1)).text


def test_the_example_and_the_limits_can_be_typed_as_shown() -> None:
    example = edit_prompt(Action.EDIT_PRICE, NOW).example
    assert edit_price(NOW, example) == EditRefusal(EditProblem.UNCHANGED)
    for limit in ("30.00", "10000000.00"):
        assert isinstance(edit_price(NOW, limit), BidRevision)


def test_the_highest_price_shown_is_one_that_is_accepted() -> None:
    """The laptop may store any limit."""
    wide = replace(NOW, ceiling_minor=2_000_000_000)
    assert "to 10000000.00 USD" in edit_prompt(Action.EDIT_PRICE, wide).text
    assert isinstance(edit_price(wide, "10000000.00"), BidRevision)


def test_the_text_question_does_not_repeat_the_text() -> None:
    prompt = edit_prompt(Action.EDIT_TEXT, NOW)
    assert prompt.text == (
        "New text for project #4242?\n"
        "Reply with the whole text. It replaces the one on the card.\n"
        "100 to 3200 characters, no contact details, and only links from your list."
    )


@pytest.mark.parametrize("action", [Action.APPROVE, Action.REJECT])
def test_only_edits_are_asked_about(action: Action) -> None:
    with pytest.raises(ValueError, match="edited"):
        edit_prompt(action, NOW)


@pytest.mark.parametrize(
    ("refusal", "words"),
    [
        (
            EditRefusal(EditProblem.NOT_A_PRICE),
            "not clear as a price. Write only the price, like 1200 or",
        ),
        (EditRefusal(EditProblem.BELOW_FLOOR), "below the floor. Allowed: 30.00 to"),
        (EditRefusal(EditProblem.ABOVE_CEILING), "above the highest allowed. Allowed: 30.00 to"),
        (EditRefusal(EditProblem.BAD_PERIOD), "the days must be 1 to 365"),
        (EditRefusal(EditProblem.UNCHANGED), "that is the same as now"),
        (EditRefusal(EditProblem.BAD_TEXT), "it cannot be used"),
    ],
)
def test_a_refusal_says_why_and_what_to_do(refusal: EditRefusal, words: str) -> None:
    text = refusal_text(refusal, NOW)
    assert text.startswith("Project #4242 was not changed: ")
    assert words in text
    assert ".." not in text
    assert text.endswith(".\nTo try again, reply to the same question message.")


def test_every_problem_of_a_text_has_its_own_words() -> None:
    texts = {refusal_text(EditRefusal(EditProblem.BAD_TEXT, i), NOW) for i in ProposalIssue}
    assert len(texts) == len(ProposalIssue)


@pytest.mark.parametrize(("text", "example"), [("", "x"), ("x", ""), ("x", "x" * 65)])
def test_a_prompt_telegram_would_refuse_cannot_be_made(text: str, example: str) -> None:
    with pytest.raises(ValueError, match="prompt"):
        Prompt(text, example)
    assert Prompt("x", "x" * MAX_EXAMPLE)


def test_the_ways_to_write_a_price_that_are_named_work() -> None:
    now = replace(NOW, amount_minor=50000)
    named = re.findall(
        r"like (\S+) or (\S+), .* like (\S+ \S+)\.",
        refusal_text(EditRefusal(EditProblem.NOT_A_PRICE), now),
    )
    ((first, second, both),) = named
    for typed in (first, second, both, edit_prompt(Action.EDIT_PRICE, NOW).example):
        assert isinstance(edit_price(now, typed), BidRevision), typed
