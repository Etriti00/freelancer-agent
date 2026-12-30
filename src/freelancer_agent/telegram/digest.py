"""The owner's daily message (spec section 9). Pure.

One message without buttons. It shows codes and numbers only, never text from a client
or a model.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Final

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS, Card

WARN_PERCENT: Final = 70


def render_digest(figures: DailyFigures) -> Card:
    """Build the daily digest card with no buttons."""
    lines: list[str] = []

    lines.append(f"Daily summary {figures.day.isoformat()}")

    lines.append(f"Runs: {figures.runs}, {figures.runs_failed} failed")

    lines.append(
        f"Projects: {figures.projects_seen} seen, "
        f"{figures.projects_triaged} triaged, "
        f"{figures.drafts_created} drafted"
    )

    lines.append(
        f"Drafts: {figures.approved} approved, "
        f"{figures.rejected} rejected, "
        f"{figures.submitted} submitted, "
        f"{figures.failed} failed, "
        f"{figures.waiting} waiting for you"
    )

    non_zero_skipped = [(r, c) for r, c in figures.skipped if c > 0]
    if non_zero_skipped:
        sorted_skipped = sorted(non_zero_skipped, key=lambda rc: (-rc[1], rc[0]))
        shown = sorted_skipped[:10]
        parts = [f"{reason} {count}" for reason, count in shown]
        if len(sorted_skipped) > 10:
            more = len(sorted_skipped) - 10
            parts.append(f"{more} more reasons")
        lines.append("Skipped: " + ", ".join(parts))

    if figures.limits_reached:
        lines.append("Limits reached: " + ", ".join(figures.limits_reached))

    usd = Decimal(figures.llm_cost_usd_micros) / Decimal(1_000_000)
    usd_str = str(usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    lines.append(f"Model spend: {usd_str} USD")

    if figures.bids_remaining is None:
        lines.append("Bids left: unknown")
    else:
        lines.append(f"Bids left: {figures.bids_remaining}")

    if figures.minutes_used is None:
        lines.append("Actions minutes: unknown")
    else:
        percent = (figures.minutes_used * 100) // figures.minutes_included
        lines.append(
            f"Actions minutes: {figures.minutes_used} of "
            f"{figures.minutes_included} this month ({percent} percent)"
        )
        if percent >= WARN_PERCENT:
            lines.append("Few Actions minutes are left: without them nothing runs until next month")

    text = "\n".join(lines)
    if utf16_length(text) > MAX_MESSAGE_UNITS:
        raise ValueError("the digest is longer than Telegram allows")
    return Card(text=text, buttons=())
