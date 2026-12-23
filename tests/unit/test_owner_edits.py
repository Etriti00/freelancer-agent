"""What the owner may type to change a price or a text."""

from __future__ import annotations

from dataclasses import replace

import pytest

from freelancer_agent.domain.owner_edits import (
    BidRevision,
    EditProblem,
    EditRefusal,
    edit_price,
    edit_text,
)
from freelancer_agent.domain.proposal_checks import AllowedLink, ProposalIssue

TEXT = "I have built scrapers like this one and can start today. " * 5 + "Shall we talk?"
NOW = BidRevision(
    project_id=4242,
    draft_id="0199f0a0-0000-7000-8000-000000000001",
    rev=1,
    amount_minor=12000,
    currency="USD",
    period_days=9,
    text=TEXT,
    floor_minor=3000,
    ceiling_minor=150000,
)
LINKS = (AllowedLink.parse("github.com/example"),)


@pytest.mark.parametrize(
    ("typed", "amount", "days"),
    [
        ("200 7", 20000, 7),
        ("200", 20000, 9),
        ("120.00 365", 12000, 365),
        ("1200 100", 120000, 100),
        (" 200.5\n1 ", 20050, 1),
        ("200,05", 20005, 9),
        ("200.50 7", 20050, 7),
        ("30", 3000, 9),
        ("1500", 150000, 9),
    ],
)
def test_a_price_makes_the_next_revision(typed: str, amount: int, days: int) -> None:
    expected = replace(NOW, rev=2, amount_minor=amount, period_days=days)
    assert edit_price(NOW, typed) == expected


@pytest.mark.parametrize(
    ("typed", "problem"),
    [
        ("29.99", EditProblem.BELOW_FLOOR),
        ("0", EditProblem.BELOW_FLOOR),
        ("1500.01", EditProblem.ABOVE_CEILING),
        ("99999999", EditProblem.ABOVE_CEILING),
        ("200 0", EditProblem.BAD_PERIOD),
        ("200.00 366", EditProblem.BAD_PERIOD),
        ("120", EditProblem.UNCHANGED),
        ("120.00 9", EditProblem.UNCHANGED),
    ],
)
def test_a_price_outside_the_limits_is_refused(typed: str, problem: EditProblem) -> None:
    assert edit_price(NOW, typed) == EditRefusal(problem)


@pytest.mark.parametrize(
    "typed",
    [
        "",
        "ok",
        "-200",
        "+200",
        "1,200",
        "1.200",
        "1 200 7",
        "1 200",
        "100 250",
        "12\t500",
        "200\u00a07",
        "1\u202f200",
        "2e2",
        "200 USD",
        "$200",
        "٢٠٠",
        "200.",
        ".5",
        "200 7.5",
        "200 7 1",
        "200.505",
        "123456789",
        "200 1000",
        "200 365",
        "NaN",
    ],
)
def test_anything_unclear_is_no_price(typed: str) -> None:
    assert edit_price(NOW, typed) == EditRefusal(EditProblem.NOT_A_PRICE)


def test_no_stored_limit_lets_an_impossible_price_through() -> None:
    """The laptop may write the limits. The content hash would refuse such a price later,
    as an error instead of an answer."""
    wide = replace(NOW, floor_minor=0, ceiling_minor=2_000_000_000)
    assert edit_price(wide, "15000000") == EditRefusal(EditProblem.ABOVE_CEILING)
    assert edit_price(wide, "0") == EditRefusal(EditProblem.BELOW_FLOOR)
    highest = edit_price(wide, "10000000")
    assert isinstance(highest, BidRevision)
    assert highest.content_hash() != wide.content_hash()


def test_a_text_is_stored_in_its_normal_form() -> None:
    typed = f"  {TEXT}\r\nIt's `quick`; $(done) \U0001f44d cafe\u0301\r\n"
    edited = edit_text(NOW, typed, LINKS)
    text = f"{TEXT}\nIt's `quick`; $(done) \U0001f44d caf\u00e9"
    assert edited == replace(NOW, rev=2, text=text)


def test_only_an_allowed_link_may_be_added() -> None:
    allowed = f"{TEXT} See https://github.com/example/work"
    assert edit_text(NOW, allowed, LINKS) == replace(NOW, rev=2, text=allowed)
    refused = EditRefusal(EditProblem.BAD_TEXT, ProposalIssue.DISALLOWED_LINK)
    assert edit_text(NOW, allowed, ()) == refused


@pytest.mark.parametrize(
    ("typed", "issue"),
    [
        (" \n", ProposalIssue.EMPTY),
        ("ok", ProposalIssue.TOO_SHORT),
        ("ok me@example.com", ProposalIssue.TOO_SHORT),  # the first of two
        (f"{TEXT} me@example.com", ProposalIssue.CONTACT_DETAILS),
        (f"{TEXT}\u200b now", ProposalIssue.HIDDEN_CHARACTERS),
        (f"{TEXT}\x00", ProposalIssue.HIDDEN_CHARACTERS),
        (f"{TEXT}\ud800", ProposalIssue.HIDDEN_CHARACTERS),
        ("word " * 700, ProposalIssue.TOO_LONG),
    ],
)
def test_a_text_that_could_not_be_sent_is_refused(typed: str, issue: ProposalIssue) -> None:
    assert edit_text(NOW, typed, LINKS) == EditRefusal(EditProblem.BAD_TEXT, issue)


def test_the_same_text_is_no_edit() -> None:
    # Judged as it would be stored: the spaces alone would make it too long.
    for typed in (f" {TEXT}\n", TEXT + " " * 3200):
        assert edit_text(NOW, typed, LINKS) == EditRefusal(EditProblem.UNCHANGED)


def test_every_change_changes_the_hash_and_no_text_is_shown() -> None:
    changed = [
        replace(NOW, rev=2),
        replace(NOW, amount_minor=12001),
        replace(NOW, period_days=4),
        replace(NOW, text=TEXT + "!"),
    ]
    assert len({one.content_hash() for one in [NOW, *changed]}) == 5
    assert "scrapers" not in repr(NOW)
