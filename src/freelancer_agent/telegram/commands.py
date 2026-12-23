"""The answers to ``/pause``, ``/resume`` and ``/status``. Pure.

A command changes nothing: anyone who can start the workflow can forge one. ``/pause``
and ``/resume`` only show a button, and its token does the work (spec section 4.4).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final

from freelancer_agent.store.decisions import COMMAND_TTL, Status
from freelancer_agent.telegram.render import CALLBACK_PREFIX, Card
from freelancer_agent.telegram.tokens import RAW_TOKEN

# How a run ends in the table. What went wrong was sent as an alert.
_OUTCOMES: Final = {None: "not finished yet", "ok": "finished", "failed": "failed"}
_MINUTES: Final = int(COMMAND_TTL.total_seconds() // 60)


class Switch(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"


_QUESTIONS: Final = {
    Switch.PAUSE: (
        "Pause the agent? The hourly run makes no new drafts, and no bid is submitted"
        " until you resume. Approved bids wait, and can expire meanwhile."
    ),
    Switch.RESUME: "Resume the agent? Approved bids that are still valid can be submitted again.",
}
_LABELS: Final = {Switch.PAUSE: "Pause", Switch.RESUME: "Resume"}
_PAUSED: Final = "The agent is paused. Send /resume to start it again."
_DONE: Final = {Switch.PAUSE: _PAUSED, Switch.RESUME: "The agent is no longer paused."}


def confirmation(switch: Switch, raw_token: str) -> Card:
    if not RAW_TOKEN.fullmatch(raw_token):
        raise ValueError("a confirmation needs a raw token")
    text = f"{_QUESTIONS[switch]}\nThe button works once, for {_MINUTES} minutes."
    return Card(text=text, buttons=(((_LABELS[switch], CALLBACK_PREFIX + raw_token),),))


def confirmed(switch: Switch) -> Card:
    """Replaces the confirmation after the tap, so its button goes too."""
    return Card(text=_DONE[switch], buttons=())


def status_card(status: Status, now: datetime) -> Card:
    lines = [
        _PAUSED if status.paused else "The agent is not paused.",
        f"Bids waiting for you: {status.waiting}",
        f"Bids approved, not submitted yet: {status.approved}",
    ]
    if status.unconfirmed:
        lines.append(f"Bids submitted, not confirmed yet: {status.unconfirmed}")
    if status.last_run is None:
        lines.append("Last hourly run: none yet")
    else:
        outcome = _OUTCOMES.get(status.last_outcome, "unknown outcome")
        lines.append(f"Last hourly run: {_ago(now - status.last_run)}, {outcome}")
    lines.append(f"As of {now.astimezone(UTC):%Y-%m-%d %H:%M} UTC")
    return Card(text="\n".join(lines), buttons=())


def _ago(past: timedelta) -> str:
    minutes = max(0, int(past.total_seconds() // 60))
    if minutes < 120:
        return f"{minutes} min ago"
    hours = minutes // 60
    return f"{hours} h ago" if hours < 48 else f"{hours // 24} days ago"
