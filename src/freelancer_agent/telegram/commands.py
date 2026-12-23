"""The answers to ``/pause``, ``/resume`` and ``/status``. Pure.

A command changes nothing: anyone who can start the workflow can forge one. ``/pause``
and ``/resume`` only show a button, and its token does the work (spec section 4.4).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final

from freelancer_agent.store.decisions import COMMAND_TTL, Status
from freelancer_agent.telegram.render import CALLBACK_PREFIX, Card
from freelancer_agent.telegram.tokens import RAW_TOKEN

_CODE: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_MINUTES: Final = int(COMMAND_TTL.total_seconds() // 60)


class Switch(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"


_QUESTIONS: Final = {
    Switch.PAUSE: (
        "Pause the agent? No new drafts and no submits until you resume."
        " Approved bids wait, and can expire meanwhile."
    ),
    Switch.RESUME: "Resume the agent? Approved bids that are still valid are submitted.",
}
_LABELS: Final = {Switch.PAUSE: "Pause", Switch.RESUME: "Resume"}
_DONE: Final = {Switch.PAUSE: "The agent is paused.", Switch.RESUME: "The agent is running."}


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
        "The agent is paused." if status.paused else "The agent is not paused.",
        f"Waiting for you: {status.waiting}",
        f"Approved, not submitted yet: {status.approved}",
    ]
    if status.unconfirmed:
        lines.append(f"Submitted, not confirmed yet: {status.unconfirmed}")
    if status.last_run is None:
        lines.append("Last hourly run: none yet")
    else:
        lines.append(f"Last hourly run: {_ago(now - status.last_run)}, {_outcome(status)}")
    lines.append(f"As of {now.astimezone(UTC):%Y-%m-%d %H:%M} UTC")
    return Card(text="\n".join(lines), buttons=())


def _outcome(status: Status) -> str:
    if status.last_outcome is None:
        return "not finished"
    # A code we wrote ourselves, checked again since it comes from a table.
    return status.last_outcome if _CODE.fullmatch(status.last_outcome) else "unknown outcome"


def _ago(past: timedelta) -> str:
    minutes = max(0, int(past.total_seconds() // 60))
    if minutes < 120:
        return f"{minutes} min ago"
    return f"{minutes // 60} h ago"
