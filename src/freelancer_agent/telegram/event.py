"""Read the one Telegram event a decide job was started for. No I/O.

The Worker checked it before (spec section 6.4), but anyone who can start the workflow
can write it, so nothing is taken on trust: unknown fields, other people and other chats
are refused. A right sender proves nothing either; only a token of a card does. Nothing
the event says is repeated in an error, since the log is public.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from freelancer_agent.telegram.tokens import RAW_TOKEN, token_hash

# The most the Worker forwards, and well above any event it can make.
MAX_TEXT: Final = 4000
MAX_EVENT_BYTES: Final = 64_000

type _Id = Annotated[int, Field(gt=0, le=2**63 - 1)]


class Command(StrEnum):
    STATUS = "/status"
    PAUSE = "/pause"
    RESUME = "/resume"


class EventError(Exception):
    """The event is not one the Worker could have sent for the owner."""

    def __init__(self, code: str) -> None:
        super().__init__(f"the event was refused: {code}")
        self.code = code


@dataclass(frozen=True, slots=True)
class TapEvent:
    update_id: int
    message_id: int
    token_hash: str


@dataclass(frozen=True, slots=True)
class ReplyEvent:
    """An answer to one of our prompts, or to any other message."""

    update_id: int
    reply_to_message_id: int
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CommandEvent:
    update_id: int
    command: Command


@dataclass(frozen=True, slots=True)
class OtherEvent:
    """Something the owner sent that means nothing here, such as a tap on a test card."""

    update_id: int


type Event = TapEvent | ReplyEvent | CommandEvent | OtherEvent


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    update_id: _Id
    kind: Literal["callback", "message"]
    from_id: _Id
    chat_id: _Id
    message_id: _Id
    token: Annotated[str, Field(max_length=64)] | None = None
    reply_to_message_id: _Id | None = None
    text: Annotated[str, Field(max_length=MAX_TEXT)] | None = None


def read_event(raw: str, owner_id: int) -> Event:
    """The event in ``raw``; ``EventError`` if it is malformed or not the owner's."""
    wire = _parse(raw)
    if wire is None:
        raise EventError("malformed")
    # In a private chat the chat has the id of the person.
    if wire.from_id != owner_id or wire.chat_id != owner_id:
        raise EventError("not_the_owner")
    if wire.kind == "callback":
        if wire.token is None or not RAW_TOKEN.fullmatch(wire.token):
            return OtherEvent(wire.update_id)
        return TapEvent(wire.update_id, wire.message_id, token_hash(wire.token))
    if wire.text is None:
        return OtherEvent(wire.update_id)
    if wire.reply_to_message_id is not None:
        return ReplyEvent(wire.update_id, wire.reply_to_message_id, wire.text)
    try:
        return CommandEvent(wire.update_id, Command(wire.text.strip()))
    except ValueError:
        return OtherEvent(wire.update_id)


def raw_token(raw: str) -> str | None:
    """The token in ``raw``, only for hiding it in the log. Whoever sent it."""
    wire = _parse(raw)
    if wire is None or wire.token is None or not RAW_TOKEN.fullmatch(wire.token):
        return None
    return wire.token


def _parse(raw: str) -> _Wire | None:
    """None instead of an error, whose message and context would quote the event."""
    try:
        if len(raw.encode()) > MAX_EVENT_BYTES:
            return None
        return _Wire.model_validate_json(raw)
    except (ValidationError, UnicodeError):
        return None
