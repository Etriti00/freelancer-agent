"""The owner's daily digest card (spec 9). Pure.

One message per day with projects seen/triaged/drafted, approvals/rejections/
submissions/failures, skip reasons, LLM spend, remaining bids, and Actions
minutes used. No buttons, plain text only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS, Card

_REASON_PATTERN = re.compile(r"^[a-z_]{1,64}$")


@dataclass(frozen=True, slots=True)
class DailyFigures:
    """All counts for one day's digest."""

    day: date
    projects_seen: int
    projects_triaged: int
    drafts_created: int
    approved: int
    rejected: int
    submitted: int
    failed: int
    skipped: tuple[tuple[str, int], ...]
    llm_cost_usd_micros: int
    bids_remaining: int | None
    minutes_used: int | None
    minutes_included: int

    def __post_init__(self) -> None:
        counts = [
            self.projects_seen,
            self.projects_triaged,
            self.drafts_created,
            self.approved,
            self.rejected,
            self.submitted,
            self.failed,
            self.llm_cost_usd_micros,
        ]
        for count in counts:
            if count < 0:
                raise ValueError("counts cannot be negative")
        if self.minutes_included <= 0:
            raise ValueError("minutes_included must be positive")
        if self.bids_remaining is not None and self.bids_remaining < 0:
            raise ValueError("bids_remaining cannot be negative")
        if self.minutes_used is not None and self.minutes_used < 0:
            raise ValueError("minutes_used cannot be negative")

        seen_reasons: set[str] = set()
        for reason, count in self.skipped:
            if count < 0:
                raise ValueError("skip counts cannot be negative")
            if not _REASON_PATTERN.fullmatch(reason):
                raise ValueError("a skip reason must be a short code")
            if reason in seen_reasons:
                raise ValueError(f"duplicate reason code: {reason}")
            seen_reasons.add(reason)


def render_digest(figures: DailyFigures) -> Card:
    """Build the daily digest card with no buttons."""
    lines: list[str] = []

    # Line 1: date
    lines.append(f"Daily summary {figures.day.isoformat()}")

    # Line 2: projects
    lines.append(
        f"Projects: {figures.projects_seen} seen, "
        f"{figures.projects_triaged} triaged, "
        f"{figures.drafts_created} drafted"
    )

    # Line 3: drafts
    lines.append(
        f"Drafts: {figures.approved} approved, "
        f"{figures.rejected} rejected, "
        f"{figures.submitted} submitted, "
        f"{figures.failed} failed"
    )

    # Line 4: skipped (only if any non-zero)
    non_zero_skipped = [(r, c) for r, c in figures.skipped if c > 0]
    if non_zero_skipped:
        sorted_skipped = sorted(non_zero_skipped, key=lambda rc: (-rc[1], rc[0]))
        shown = sorted_skipped[:10]
        parts = [f"{reason} {count}" for reason, count in shown]
        if len(sorted_skipped) > 10:
            more = len(sorted_skipped) - 10
            parts.append(f"{more} more reasons")
        lines.append("Skipped: " + ", ".join(parts))

    # Line 5: model spend (micros to USD, 2 decimals, ROUND_HALF_UP)
    usd = Decimal(figures.llm_cost_usd_micros) / Decimal(1_000_000)
    usd_str = str(usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    lines.append(f"Model spend: {usd_str} USD")

    # Line 6: bids left
    if figures.bids_remaining is None:
        lines.append("Bids left: unknown")
    else:
        lines.append(f"Bids left: {figures.bids_remaining}")

    # Line 7: minutes
    if figures.minutes_used is None:
        lines.append("Actions minutes: unknown")
    else:
        percent = (figures.minutes_used * 100) // figures.minutes_included
        lines.append(
            f"Actions minutes: {figures.minutes_used} of "
            f"{figures.minutes_included} this month ({percent} percent)"
        )

    text = "\n".join(lines)
    if utf16_length(text) > MAX_MESSAGE_UNITS:
        raise ValueError("the digest is longer than Telegram allows")
    return Card(text=text, buttons=())
