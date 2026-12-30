"""Unit tests for the daily digest renderer."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import date
from string import ascii_lowercase
from typing import Any

import pytest

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.digest import render_digest
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS

NORMAL = DailyFigures(
    day=date(2026, 12, 22),
    runs=16,
    runs_failed=1,
    projects_seen=120,
    projects_triaged=14,
    drafts_created=2,
    approved=1,
    rejected=1,
    submitted=1,
    failed=0,
    waiting=0,
    skipped=(("too_many_bids", 40), ("language", 12)),
    limits_reached=("drafts_per_day",),
    llm_cost_usd_micros=420_000,
    bids_remaining=3,
    minutes_used=820,
    minutes_included=2000,
)

ZERO = DailyFigures(
    day=date(2026, 12, 22),
    runs=0,
    runs_failed=0,
    projects_seen=0,
    projects_triaged=0,
    drafts_created=0,
    approved=0,
    rejected=0,
    submitted=0,
    failed=0,
    waiting=0,
    skipped=(),
    limits_reached=(),
    llm_cost_usd_micros=0,
    bids_remaining=None,
    minutes_used=None,
    minutes_included=2000,
)


def test_normal_day_matches_exact_text() -> None:
    card = render_digest(NORMAL)
    assert card.buttons == ()
    assert card.text == (
        "Daily summary 2026-12-22\n"
        "Runs: 16, 1 failed\n"
        "Projects: 120 seen, 14 triaged, 2 drafted\n"
        "Drafts: 1 approved, 1 rejected, 1 submitted, 0 failed, 0 waiting for you\n"
        "Skipped: too_many_bids 40, language 12\n"
        "Limits reached: drafts_per_day\n"
        "Model spend: 0.42 USD\n"
        "Bids left: 3\n"
        "Actions minutes: 820 of 2000 this month (41 percent)"
    )


def test_everything_zero_or_unknown() -> None:
    card = render_digest(ZERO)
    assert card.text == (
        "Daily summary 2026-12-22\n"
        "Runs: 0, 0 failed\n"
        "Projects: 0 seen, 0 triaged, 0 drafted\n"
        "Drafts: 0 approved, 0 rejected, 0 submitted, 0 failed, 0 waiting for you\n"
        "Model spend: 0.00 USD\n"
        "Bids left: unknown\n"
        "Actions minutes: unknown"
    )


def test_skipped_sorted_by_count_desc_then_name() -> None:
    fig = replace(
        NORMAL,
        skipped=(
            ("aaa", 5),
            ("bbb", 5),
            ("ccc", 3),
            ("ddd", 3),
            ("eee", 1),
        ),
    )
    card = render_digest(fig)
    # aaa and bbb tied at 5 -> alphabetical
    # ccc and ddd tied at 3 -> alphabetical
    assert "Skipped: aaa 5, bbb 5, ccc 3, ddd 3, eee 1" in card.text


def test_skipped_zero_counts_omitted() -> None:
    fig = replace(NORMAL, skipped=(("reason_a", 0), ("reason_b", 5)))
    card = render_digest(fig)
    assert "Skipped: reason_b 5" in card.text
    assert "reason_a" not in card.text


def test_skipped_line_omitted_when_empty() -> None:
    fig = replace(NORMAL, skipped=())
    card = render_digest(fig)
    for line in card.text.split("\n"):
        assert not line.startswith("Skipped:")


def test_skipped_at_most_10_then_more() -> None:
    # 11 non-zero reasons -> 10 shown + "1 more reasons"
    reasons = tuple((letter, 11) for letter in ascii_lowercase[:11])
    fig = replace(NORMAL, skipped=reasons)
    card = render_digest(fig)
    assert card.text.count("more reasons") == 1
    assert ", 1 more reasons" in card.text
    lines = card.text.split("\n")
    skipped_line = next(line for line in lines if line.startswith("Skipped:"))
    shown = skipped_line[len("Skipped: ") :].split(", ")
    assert len(shown) == 11  # 10 reasons + "1 more reasons"


def test_model_spend_rounding_half_up_5000_micros() -> None:
    # 5000 micros = 0.005 USD -> rounds to 0.01
    fig = replace(NORMAL, llm_cost_usd_micros=5_000)
    card = render_digest(fig)
    assert "Model spend: 0.01 USD" in card.text


def test_model_spend_rounding_half_up_4999_micros() -> None:
    # 4999 micros = 0.004999 USD -> rounds to 0.00
    fig = replace(NORMAL, llm_cost_usd_micros=4_999)
    card = render_digest(fig)
    assert "Model spend: 0.00 USD" in card.text


def test_minutes_percent_rounded_down() -> None:
    # 820 of 2000 = 41.0% -> 41
    fig = replace(NORMAL, minutes_used=820, minutes_included=2000)
    card = render_digest(fig)
    assert "(41 percent)" in card.text

    # 819 of 2000 = 40.95% -> 40
    fig = replace(NORMAL, minutes_used=819, minutes_included=2000)
    card = render_digest(fig)
    assert "(40 percent)" in card.text


def test_the_owner_is_warned_from_70_percent_of_the_minutes() -> None:
    warning = "Few Actions minutes are left"
    assert warning in render_digest(replace(NORMAL, minutes_used=1400)).text
    assert warning not in render_digest(replace(NORMAL, minutes_used=1399)).text


def test_minutes_percent_over_100() -> None:
    fig = replace(NORMAL, minutes_used=2500, minutes_included=2000)
    card = render_digest(fig)
    assert "(125 percent)" in card.text


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        *(
            ({name: -1}, "negative")
            for name in (
                "projects_seen",
                "projects_triaged",
                "drafts_created",
                "approved",
                "rejected",
                "submitted",
                "failed",
                "runs",
                "runs_failed",
                "waiting",
                "llm_cost_usd_micros",
                "bids_remaining",
                "minutes_used",
            )
        ),
        ({"skipped": (("reason", -1),)}, "negative"),
        ({"minutes_included": 0}, "positive"),
        ({"limits_reached": ("Free text",)}, "short code"),
        ({"skipped": (("reason", 1), ("reason", 2))}, "duplicate reason"),
        *(
            ({"skipped": ((code, 1),)}, "short code")
            for code in ("Reason", "reason-", "reason ", "reason\n", "r" * 65, "")
        ),
    ],
)
def test_impossible_figures_are_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        replace(NORMAL, **changes)


def test_the_longest_digest_fits_one_message() -> None:
    most = 2**63 - 1
    counts = {
        field.name: most
        for field in fields(DailyFigures)
        if field.name not in ("day", "skipped", "limits_reached")
    }
    codes = tuple(("a" * 63 + letter, most) for letter in ascii_lowercase)
    card = render_digest(
        DailyFigures(
            day=date(9999, 12, 31), skipped=codes, limits_reached=("a" * 64,) * 2, **counts
        )
    )
    assert utf16_length(card.text) <= MAX_MESSAGE_UNITS
