from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from freelancer_agent.domain.proposal_checks import MAX_PROPOSAL_UNITS
from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram import render
from freelancer_agent.telegram.render import (
    HEADER_UNITS,
    MAX_MESSAGE_UNITS,
    NOTE_UNITS,
    Action,
    CardView,
    ClientView,
    StatusNote,
    clip_units,
)

EMOJI = "\U0001f600"  # two UTF-16 units
TOKENS = {action: "A" * 22 for action in Action}
VIEW = CardView(
    project_id=40810453,
    title="Python scraper for product pages",
    project_type="fixed",
    currency="INR",
    fit_score=82,
    bid_count=3,
    bid_avg=Decimal("1050"),
    client=ClientView(
        name="acme", country="IN", rating=Decimal("4.9"), review_count=23, payment_verified=True
    ),
    budget_min=Decimal(1500),
    budget_max=Decimal(12500),
    worth_low=Decimal(8000),
    worth_high=Decimal(12000),
    hours_low=Decimal(3),
    hours_high=Decimal(6),
    amount=Decimal("7019.85"),
    period_days=5,
    floor=Decimal("7019.85"),
    adjusted=True,
    risks=("scope: site may block scraping",),
    injection_signals=(),
    warnings=(),
    price_rationale="Within budget.",
    rev=1,
    text="Hello, I can build this scraper.\nEtrit",
)


def test_a_card_shows_every_decision_fact_then_the_exact_proposal() -> None:
    card = render.render(VIEW, TOKENS)
    assert card.text == (
        "Project: Python scraper for product pages (#40810453)\n"
        "Fit 82/100 | Competition: 3 bids, avg 1,050.00 INR\n"
        "Client: acme | IN | rating 4.9 (23) | payment verified\n"
        "Budget: 1,500.00 to 12,500.00 INR (fixed)\n"
        "Estimated worth: 8,000.00 to 12,000.00 INR (3 to 6 h)\n"
        "Suggested: 7,019.85 INR in 5 days | Floor: 7,019.85 INR | Adjusted by policy: yes\n"
        "Risks: scope: site may block scraping\n"
        "Injection signals: none\n"
        "Check warnings: none\n"
        "Why this price: Within budget.\n"
        "--- Proposal (rev 1) ---\n"
        "Hello, I can build this scraper.\nEtrit"
    )


def test_buttons_carry_tokens_with_approve_alone_on_top() -> None:
    card = render.render(VIEW, {**TOKENS, Action.APPROVE: "ok" * 11})
    assert card.buttons == (
        (("Approve", "t:" + "ok" * 11),),
        (("Change price", "t:" + "A" * 22), ("Edit text", "t:" + "A" * 22)),
        (("Reject", "t:" + "A" * 22),),
    )


def test_a_card_without_tokens_has_no_buttons() -> None:
    assert render.render(VIEW, None).buttons == ()


def test_callback_data_over_64_bytes_is_refused() -> None:
    with pytest.raises(ValueError, match="64 bytes"):
        render.render(VIEW, {**TOKENS, Action.REJECT: "x" * 63})


def test_header_line_budgets_fit_the_header() -> None:
    assert sum(render._LINE_UNITS) <= HEADER_UNITS  # pyright: ignore[reportPrivateUsage]


@pytest.mark.parametrize("note", [None, *StatusNote])
def test_the_worst_case_card_fits_telegram(note: StatusNote | None) -> None:
    # Client and model text at its longest and widest, with line breaks, a full
    # length proposal of emoji, and every status note.
    long = ("\n" + EMOJI + "x") * 2_000
    worst = replace(
        VIEW,
        title=long,
        client=ClientView(
            name=long,
            country=long,
            rating=Decimal("4.99"),
            review_count=10**9,
            payment_verified=False,
        ),
        budget_min=Decimal("9999999.99"),
        budget_max=Decimal("10000000"),
        bid_avg=Decimal("123456789012.34"),
        worth_low=Decimal(10_000_000),
        worth_high=Decimal(10_000_000),
        hours_low=Decimal(10_000),
        hours_high=Decimal(10_000),
        amount=Decimal("10000000.00"),
        floor=Decimal("10000000.00"),
        period_days=365,
        risks=(long,) * 15,
        injection_signals=tuple("x" * 30 for _ in range(7)),
        warnings=tuple("y" * 30 for _ in range(5)),
        price_rationale=long,
        rev=10**6,
        text=EMOJI * (MAX_PROPOSAL_UNITS // 2),
        note=note,
    )
    card = render.render(worst, TOKENS)
    assert utf16_length(card.text) <= MAX_MESSAGE_UNITS
    header, proposal = card.text.split("\n--- Proposal (rev 1000000) ---\n")
    assert proposal == worst.text  # never shortened
    assert utf16_length(header) <= HEADER_UNITS + NOTE_UNITS
    # Client text cannot add lines: ten header lines, plus the note when present.
    assert header.count("\n") == (10 if note else 9)
    # Facts the owner decides on are never cut.
    assert "Suggested: 10,000,000.00 INR in 365 days" in header
    assert "Floor: 10,000,000.00 INR" in header


def test_clipping_never_splits_a_surrogate_pair() -> None:
    clipped = clip_units("a" + EMOJI * 10, 3)
    assert clipped == "a\u2026"  # the emoji needs 2 units, only 1 is left
    clipped.encode("utf-8")  # a lone surrogate would fail here
    assert clip_units("a" + EMOJI, 3) == "a" + EMOJI
    assert clip_units("one\ntwo\r\nthree", 50) == "one two three"


def test_a_proposal_over_the_cap_is_refused_not_cut() -> None:
    with pytest.raises(ValueError, match="longer than a card"):
        render.render(replace(VIEW, text="x" * (MAX_PROPOSAL_UNITS + 1)), TOKENS)


def test_unknown_client_and_estimate_say_so() -> None:
    card = render.render(
        replace(VIEW, client=None, worth_low=None, hours_low=None, bid_avg=None), None
    )
    assert "Client: unknown\n" in card.text
    assert "Estimated worth: unknown\n" in card.text
    assert "3 bids, no average" in card.text


def test_an_hourly_project_says_its_budget_is_a_rate() -> None:
    assert "(hourly rate)" in render.render(replace(VIEW, project_type="hourly"), None).text


def test_a_status_note_is_its_own_line() -> None:
    card = render.render(replace(VIEW, note=StatusNote.SUBMITTED), None)
    assert "Why this price: Within budget.\nStatus: Submitted\n--- Proposal" in card.text
