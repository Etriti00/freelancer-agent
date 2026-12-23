"""Reading the event of a decide job: only what the Worker sends for the owner passes."""

from __future__ import annotations

import json
from typing import Any

import pytest

from freelancer_agent.telegram.event import (
    MAX_TEXT,
    Command,
    CommandEvent,
    EventError,
    OtherEvent,
    ReplyEvent,
    TapEvent,
    read_event,
)
from freelancer_agent.telegram.tokens import mint_token_set, token_hash

OWNER = 42
TOKEN = next(iter(mint_token_set().raw.values()))


def event(**changes: Any) -> str:
    base = {"update_id": 7, "kind": "message", "from_id": OWNER, "chat_id": OWNER, "message_id": 9}
    return json.dumps(base | changes)


def test_a_tap_carries_only_the_hash_of_its_token() -> None:
    found = read_event(event(kind="callback", token=TOKEN), OWNER)
    assert found == TapEvent(7, 9, token_hash(TOKEN))
    assert TOKEN not in repr(found)


@pytest.mark.parametrize("token", [None, "test", "", TOKEN + "=", TOKEN + "\n", "t:" + TOKEN])
def test_a_button_without_a_real_token_means_nothing(token: str | None) -> None:
    assert read_event(event(kind="callback", token=token), OWNER) == OtherEvent(7)


def test_a_reply_keeps_its_text_as_it_is() -> None:
    text = 'I\'ll do it; `rm` $(x) "now"\n\U0001f44d'
    found = read_event(event(reply_to_message_id=5, text=text), OWNER)
    assert found == ReplyEvent(7, 5, text)
    assert "rm" not in repr(found)


@pytest.mark.parametrize("command", list(Command))
def test_a_command_is_known_by_its_whole_text(command: Command) -> None:
    assert read_event(event(text=f" {command.value}\n"), OWNER) == CommandEvent(7, command)
    assert read_event(event(text=f"{command.value} now"), OWNER) == OtherEvent(7)
    # As an answer to a prompt it is an answer.
    answer = read_event(event(text=command.value, reply_to_message_id=5), OWNER)
    assert answer == ReplyEvent(7, 5, command.value)


@pytest.mark.parametrize("changes", [{}, {"text": "approve"}, {"reply_to_message_id": 5}])
def test_anything_else_means_nothing(changes: dict[str, Any]) -> None:
    assert read_event(event(**changes), OWNER) == OtherEvent(7)


def test_a_token_in_a_message_is_no_tap() -> None:
    assert read_event(event(token=TOKEN, text=TOKEN), OWNER) == OtherEvent(7)


@pytest.mark.parametrize("changes", [{"from_id": 43}, {"chat_id": 43}])
def test_someone_else_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(EventError) as caught:
        read_event(event(kind="callback", token=TOKEN, **changes), OWNER)
    assert caught.value.code == "not_the_owner"


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "null",
        "[]",
        "{",
        "\ud800",
        event(extra="hunter2"),
        event(kind="edited_message"),
        event(update_id="7"),
        event(update_id=True),
        event(update_id=0),
        event(update_id=2**63),
        event(from_id=-1),
        event(message_id=None),
        event(reply_to_message_id=0),
        event(text=5),
        event(text="x" * (MAX_TEXT + 1)),
        event(token="x" * 65),
        event() + " " * 64_000,
    ],
)
def test_a_malformed_event_is_refused_without_quoting_it(raw: str) -> None:
    with pytest.raises(EventError) as caught:
        read_event(raw, OWNER)
    assert caught.value.code == "malformed"
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)


def test_the_longest_text_fits_whatever_its_characters() -> None:
    longest = event(text="\U0001f44d" * MAX_TEXT, reply_to_message_id=5)
    assert isinstance(read_event(longest, OWNER), ReplyEvent)
