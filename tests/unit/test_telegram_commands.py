"""What the owner reads after a command."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from freelancer_agent.runner.hourly import FAILED, OK
from freelancer_agent.store.decisions import Status
from freelancer_agent.telegram.commands import Switch, confirmation, confirmed, status_card
from freelancer_agent.telegram.tokens import mint_token, token_hash

NOW = datetime(2026, 12, 23, 14, 30, tzinfo=UTC)
STATUS = Status(False, 2, 1, 0, NOW - timedelta(minutes=73), OK)


@pytest.mark.parametrize(("switch", "label"), [(Switch.PAUSE, "Pause"), (Switch.RESUME, "Resume")])
def test_a_confirmation_has_one_button_with_its_token(switch: Switch, label: str) -> None:
    raw, digest = mint_token()
    card = confirmation(switch, raw)
    assert card.buttons == (((label, f"t:{raw}"),),)
    assert token_hash(raw) == digest
    assert card.text.startswith(f"{label} the agent? ")
    assert card.text.endswith("\nThe button works once, for 10 minutes.")
    assert raw not in card.text


def test_only_a_real_token_gets_a_button() -> None:
    with pytest.raises(ValueError, match="raw token") as refused:
        confirmation(Switch.PAUSE, "hunter2")
    assert "hunter2" not in str(refused.value)


def test_afterwards_the_message_says_what_is_so_without_a_button() -> None:
    assert (confirmed(Switch.PAUSE).text, confirmed(Switch.PAUSE).buttons) == (
        "The agent is paused. Send /resume to start it again.",
        (),
    )
    assert confirmed(Switch.RESUME).text == "The agent is no longer paused."


def test_the_status_is_short_and_dated() -> None:
    assert status_card(STATUS, NOW).text == (
        "The agent is not paused.\n"
        "Bids waiting for you: 2\n"
        "Bids approved, not submitted yet: 1\n"
        "Last hourly run: 73 min ago, finished\n"
        "As of 2026-12-23 14:30 UTC"
    )


@pytest.mark.parametrize(
    ("changed", "line"),
    [
        (replace(STATUS, paused=True), "The agent is paused. Send /resume to start it again.\n"),
        (replace(STATUS, unconfirmed=1), "Bids submitted, not confirmed yet: 1"),
        (replace(STATUS, last_run=None), "Last hourly run: none yet"),
        (replace(STATUS, last_run=NOW - timedelta(hours=3, minutes=59)), "3 h ago, finished"),
        (replace(STATUS, last_run=NOW - timedelta(hours=47, minutes=59)), "47 h ago, finished"),
        (replace(STATUS, last_run=NOW - timedelta(hours=48)), "2 days ago, finished"),
        (replace(STATUS, last_run=NOW + timedelta(minutes=2)), "0 min ago, finished"),
        (replace(STATUS, last_outcome=None), "73 min ago, not finished yet"),
        (replace(STATUS, last_outcome=FAILED), "73 min ago, failed\n"),
        (replace(STATUS, last_outcome="tap\nhere"), "73 min ago, unknown outcome"),
    ],
)
def test_the_status_says_what_is_unusual(changed: Status, line: str) -> None:
    assert line in status_card(changed, NOW).text
