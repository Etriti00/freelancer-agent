"""The owner's daily message (spec section 9). Pure.

One message without buttons. It shows words of our own and numbers only, never text from a client
or a model.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from freelancer_agent.domain.digest import DailyFigures
from freelancer_agent.domain.text_scan import utf16_length
from freelancer_agent.telegram.render import MAX_MESSAGE_UNITS, Card


def render_digest(figures: DailyFigures) -> Card:
    """Build the daily digest card with no buttons."""
    lines: list[str] = []

    lines.append(f"Daily summary {figures.day.isoformat()}")

    lines.append(f"Runs: {figures.runs}, {figures.runs_failed} failed")

    drafted = f"{figures.drafts_created} drafted"
    if figures.drafts_from_laptop:
        drafted += f", {figures.drafts_from_laptop} more from the laptop"
    lines.append(
        f"Projects: {figures.projects_seen} seen, {figures.projects_triaged} rated, {drafted}"
    )

    lines.append(
        f"You: {figures.approved} approved, {figures.rejected} rejected, "
        f"{figures.waiting} waiting for you now"
    )

    lines.append(f"Bids: {figures.submitted} sent, {figures.failed} failed")

    non_zero_skipped = [(r, c) for r, c in figures.skipped if c > 0]
    if non_zero_skipped:
        sorted_skipped = sorted(non_zero_skipped, key=lambda rc: (-rc[1], rc[0]))
        shown = sorted_skipped[:10]
        parts = [f"{_words(reason)} {count}" for reason, count in shown]
        if len(sorted_skipped) > 10:
            more = len(sorted_skipped) - 10
            parts.append(f"{more} more reasons")
        lines.append("Skipped: " + ", ".join(parts))

    if figures.limits_reached:
        lines.append("Limits reached: " + ", ".join(map(_words, figures.limits_reached)))

    usd = Decimal(figures.llm_cost_usd_micros) / Decimal(1_000_000)
    usd_str = str(usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    lines.append(f"Model spend: {usd_str} USD")

    if figures.bids_remaining is None:
        lines.append("Bids left: unknown")
    else:
        lines.append(f"Bids left: {figures.bids_remaining}")

    text = "\n".join(lines)
    if utf16_length(text) > MAX_MESSAGE_UNITS:
        raise ValueError("the digest is longer than Telegram allows")
    return Card(text=text, buttons=())


def _words(code: str) -> str:
    return code.replace("_", " ")
