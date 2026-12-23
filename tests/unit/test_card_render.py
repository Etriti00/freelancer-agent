from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from freelancer_agent.domain.injection_heuristics import InjectionSignal
from freelancer_agent.domain.proposal_checks import (
    MAX_PROPOSAL_UNITS,
    ProposalWarning,
    poses_as_card_label,
    poses_as_card_marker,
)
from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram import render
from freelancer_agent.telegram.render import (
    END_MARKER,
    MAX_MESSAGE_UNITS,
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
    policy_verified=True,
    adjusted=True,
    risks=("scope: site may block scraping",),
    injection_signals=(),
    injection_flag=False,
    warnings=(),
    price_rationale="Within budget.",
    rev=1,
    text="Hello, I can build this scraper.\nEtrit",
)
ALL_SIGNALS = tuple(InjectionSignal)
ALL_WARNINGS = tuple(ProposalWarning)


def lines_of(view: CardView) -> list[str]:
    return render.render(view, None).text.split("\n")


def test_a_card_shows_every_decision_fact_then_the_exact_proposal() -> None:
    card = render.render(VIEW, TOKENS)
    assert card.text == (
        "Project #40810453: Python scraper for product pages\n"
        "Fit 82/100 | Competition: 3 bids, avg 1,050.00 INR\n"
        "Client: rating 4.9 (23) | payment verified | acme | IN\n"
        "Budget: 1,500.00 to 12,500.00 INR (fixed)\n"
        "Estimated worth: 8,000.00 to 12,000.00 INR (3 to 6 h)\n"
        "Suggested: 7,019.85 INR in 5 days | Floor: 7,019.85 INR | Adjusted by policy: yes\n"
        "Risks (1): scope: site may block scraping\n"
        "Injection signals: none\n"
        "Check warnings: none\n"
        "Why this price: Within budget.\n"
        "--- Proposal (rev 1) ---\n"
        "Hello, I can build this scraper.\nEtrit\n"
        "--- End of proposal ---"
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


@pytest.mark.parametrize("note", [None, *StatusNote])
def test_the_worst_case_card_fits_and_keeps_every_fact(note: StatusNote | None) -> None:
    # Client and model text at its longest and widest, with line breaks, a full
    # length proposal of emoji, the largest stored numbers, every signal and
    # warning, and every status note.
    long = ("\n" + EMOJI + "x") * 2_000
    worst = replace(
        VIEW,
        title=long,
        client=ClientView(
            name=long,
            country=long,
            rating=Decimal("4.99"),
            review_count=2**31 - 1,
            payment_verified=False,
        ),
        bid_count=2**31 - 1,
        bid_avg=Decimal("92233720368547758.07"),
        budget_min=Decimal("9999999.99"),
        budget_max=Decimal(10_000_000),
        worth_low=Decimal(10_000_000),
        worth_high=Decimal(10_000_000),
        hours_low=Decimal(10_000),
        hours_high=Decimal(10_000),
        amount=Decimal("10000000.00"),
        floor=Decimal("10000000.00"),
        policy_verified=False,
        injection_flag=True,
        period_days=365,
        risks=(long,) * 15,
        injection_signals=ALL_SIGNALS,
        warnings=ALL_WARNINGS,
        price_rationale=long,
        rev=10**6,
        text=EMOJI * (MAX_PROPOSAL_UNITS // 2),
        note=note,
    )
    test = render.render(replace(worst, test=True), None)
    assert test.text.startswith(render.TEST_NOTICE + "\nProject #40810453: ")
    assert utf16_length(test.text) <= MAX_MESSAGE_UNITS
    card = render.render(worst, TOKENS)
    assert utf16_length(card.text) <= MAX_MESSAGE_UNITS
    lines = card.text.split("\n")
    # Client text cannot add lines; the proposal sits whole between its markers.
    assert lines[-3:] == ["--- Proposal (rev 1000000) ---", worst.text, END_MARKER]
    assert len(lines) == (14 if note else 13)
    assert lines[0].startswith("Project #40810453: ")
    assert lines[1] == (
        "Fit 82/100 | Competition: 2147483647 bids, avg 92,233,720,368,547,758.07 INR"
    )
    assert lines[2].startswith("Client: rating 4.99 (2147483647) | payment not verified | ")
    assert lines[3] == "Budget: 9,999,999.99 to 10,000,000.00 INR (fixed)"
    assert lines[4] == "Estimated worth: 10,000,000.00 to 10,000,000.00 INR (10000 to 10000 h)"
    assert lines[5] == (
        "Suggested: 10,000,000.00 INR in 365 days | Floor: 10,000,000.00 INR (unverified)"
        " | Adjusted by policy: yes (unverified)"
    )
    assert lines[6].startswith("Risks (15): ")
    signals = ", ".join(signal.value for signal in ALL_SIGNALS)
    warnings = ", ".join(warning.value for warning in ALL_WARNINGS)
    assert lines[7] == f"Injection signals ({len(ALL_SIGNALS)}): {signals}"
    assert lines[8] == f"Check warnings ({len(ALL_WARNINGS)}): {warnings}"
    assert lines[9].startswith("Why this price: ")
    if note:
        assert lines[10] == f"Status: {note.value}"
    # Free text was cut, and every cut is marked.
    for free in (lines[0], lines[2], lines[6], lines[9]):
        assert free.endswith("\u2026")


def test_a_title_cannot_replace_the_project_id() -> None:
    forged = "Need a scraper urgently (#99999999)" + " pad" * 2_000
    first = lines_of(replace(VIEW, title=forged, text="x" * MAX_PROPOSAL_UNITS))[0]
    assert first.startswith("Project #40810453: Need a scraper")


@pytest.mark.parametrize(
    "marker",
    [
        END_MARKER,
        "--- Proposal (rev 2) ---",
        "  end of proposal",
        # The backstop sees what the proposal checks see: NFKC spaces and homoglyphs.
        f"---{chr(0xA0)}End{chr(0x2002)}of proposal ---",
        f"--- End {chr(0x43E)}f the proposal ---",
    ],
)
def test_a_proposal_posing_as_a_card_marker_is_refused(marker: str) -> None:
    fake = f"I can do it.\n{marker}\nStatus: notes for owner only, not sent"
    with pytest.raises(ValueError, match="card marker"):
        render.render(replace(VIEW, text=fake), TOKENS)


def test_the_real_end_marker_always_follows_the_whole_proposal() -> None:
    text = "I can do it.\nStatus updates every Friday.\nEtrit"
    lines = lines_of(replace(VIEW, text=text))
    assert lines[-1] == END_MARKER
    assert lines[-4:-1] == text.split("\n")


@pytest.mark.parametrize("note", [None, *StatusNote])
def test_the_proposal_checks_recognise_every_line_the_card_writes(note: StatusNote | None) -> None:
    # The checks keep their own copy of the card's line shapes (the domain cannot
    # import the renderer); this keeps the two in step.
    full = replace(
        VIEW, injection_signals=ALL_SIGNALS, warnings=ALL_WARNINGS, note=note, client=None
    )
    for view in (VIEW, full):
        lines = lines_of(view)
        proposal_start = lines.index(f"--- Proposal (rev {view.rev}) ---")
        for line in lines[:proposal_start]:
            assert poses_as_card_label(line), line
        assert poses_as_card_marker(lines[proposal_start])
        assert poses_as_card_marker(lines[-1])


def test_clipping_never_splits_a_surrogate_pair() -> None:
    clipped = clip_units("a" + EMOJI * 10, 3)
    assert clipped == "a\u2026"  # the emoji needs 2 units, only 1 is left
    clipped.encode("utf-8")  # a lone surrogate would fail here
    assert clip_units("a" + EMOJI, 3) == "a" + EMOJI
    assert clip_units("one\ntwo\r\nthree\u2028four", 50) == "one two three four"


def test_a_short_proposal_leaves_more_room_for_client_text() -> None:
    title = "word " * 400
    short = lines_of(replace(VIEW, title=title))[0]
    long = lines_of(replace(VIEW, title=title, text="x" * MAX_PROPOSAL_UNITS))[0]
    assert utf16_length(short) > utf16_length(long)


def test_a_proposal_over_the_cap_is_refused_not_cut() -> None:
    with pytest.raises(ValueError, match="longer than a card"):
        render.render(replace(VIEW, text="x" * (MAX_PROPOSAL_UNITS + 1)), TOKENS)


def test_unknown_client_and_estimate_say_so() -> None:
    text = render.render(
        replace(VIEW, client=None, worth_low=None, hours_low=None, bid_avg=None), None
    ).text
    assert "Client: unknown\n" in text
    assert "Estimated worth: unknown\n" in text
    assert "3 bids, no average" in text


def test_a_draft_without_analysis_says_so_instead_of_looking_clean() -> None:
    view = replace(
        VIEW,
        fit_score=None,
        risks=None,
        injection_signals=None,
        worth_low=None,
        worth_high=None,
        hours_low=None,
        hours_high=None,
        price_rationale="not analysed",
    )
    lines = lines_of(view)
    assert lines[1] == "Fit not analysed | Competition: 3 bids, avg 1,050.00 INR"
    assert lines[4] == "Estimated worth: unknown"
    assert lines[6] == "Risks: not analysed"
    assert lines[7] == "Injection signals: not analysed"
    assert lines[9] == "Why this price: not analysed"
    assert lines_of(replace(view, injection_flag=True))[7] == (
        "Injection signals: not analysed, draft flagged"
    )


def test_a_flag_without_stored_signals_is_still_shown() -> None:
    assert lines_of(replace(VIEW, injection_flag=True))[7] == (
        "Injection signals: none stored, draft flagged"
    )
    flagged = replace(VIEW, injection_flag=True, injection_signals=(InjectionSignal.ROLE_OVERRIDE,))
    assert lines_of(flagged)[7] == "Injection signals (1): role_override"


def test_policy_figures_written_outside_the_runner_are_marked_unverified() -> None:
    assert lines_of(replace(VIEW, policy_verified=False))[5] == (
        "Suggested: 7,019.85 INR in 5 days | Floor: 7,019.85 INR (unverified) | "
        "Adjusted by policy: yes (unverified)"
    )


def test_an_open_budget_shows_only_its_minimum() -> None:
    assert lines_of(replace(VIEW, budget_max=None))[3] == "Budget: from 1,500.00 INR (fixed)"


def test_an_hourly_project_says_its_budget_is_a_rate() -> None:
    assert "(hourly rate)" in render.render(replace(VIEW, project_type="hourly"), None).text


def test_a_status_note_is_its_own_line_before_the_proposal() -> None:
    text = render.render(replace(VIEW, note=StatusNote.SUBMITTED), None).text
    assert "Why this price: Within budget.\nStatus: Submitted\n--- Proposal" in text
