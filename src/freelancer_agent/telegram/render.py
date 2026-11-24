"""The owner's approval card: plain text and buttons (spec 4.6). Pure.

The card is sent as plain text with no parse mode, so nothing in client or
model text can become markup and nothing needs escaping. Every length is
measured in UTF-16 code units, the stricter reading of Telegram's 4096
character limit. Header lines have fixed budgets that together stay within 720
units, the status note line has 80, and the proposal is shown in full (at most
3200 units, which the proposal checks guarantee): the owner approves exactly
the text that will be sent, so it is never shortened here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from freelancer_agent.domain.proposal_checks import MAX_PROPOSAL_UNITS
from freelancer_agent.domain.text_scan import utf16_length

MAX_MESSAGE_UNITS = 4096
HEADER_UNITS = 720
NOTE_UNITS = 80
ELLIPSIS = "\u2026"


class StatusNote(StrEnum):
    """Fixed notes added when a card is edited after the fact."""

    SUBMITTED = "Submitted"
    PROJECT_CLOSED = "Project closed"
    ALREADY_BID = "You already bid"
    NO_BIDS_LEFT = "No bids left, reserve kept"
    DRAFT_CHANGED = "This draft changed"
    EXPIRED = "Expired"
    REJECTED = "Rejected"


class Action(StrEnum):
    APPROVE = "approve"
    EDIT_PRICE = "edit_price"
    EDIT_TEXT = "edit_text"
    REJECT = "reject"


BUTTON_LABELS: dict[Action, str] = {
    Action.APPROVE: "Approve",
    Action.EDIT_PRICE: "Change price",
    Action.EDIT_TEXT: "Edit text",
    Action.REJECT: "Reject",
}
# Approve alone on the first row, so it is the one obvious action.
BUTTON_ROWS: tuple[tuple[Action, ...], ...] = (
    (Action.APPROVE,),
    (Action.EDIT_PRICE, Action.EDIT_TEXT),
    (Action.REJECT,),
)
CALLBACK_PREFIX = "t:"
MAX_CALLBACK_BYTES = 64


@dataclass(frozen=True, slots=True)
class ClientView:
    name: str | None
    country: str | None
    rating: Decimal | None
    review_count: int | None
    payment_verified: bool | None


@dataclass(frozen=True, slots=True)
class CardView:
    """Everything one card shows; amounts are decimals in the project currency."""

    project_id: int
    title: str
    project_type: str
    currency: str
    fit_score: int
    bid_count: int
    bid_avg: Decimal | None
    client: ClientView | None
    budget_min: Decimal
    budget_max: Decimal
    worth_low: Decimal | None
    worth_high: Decimal | None
    hours_low: Decimal | None
    hours_high: Decimal | None
    amount: Decimal
    period_days: int
    floor: Decimal
    adjusted: bool
    risks: tuple[str, ...]
    injection_signals: tuple[str, ...]
    warnings: tuple[str, ...]
    price_rationale: str
    rev: int
    text: str
    note: StatusNote | None = None


@dataclass(frozen=True, slots=True)
class Card:
    text: str
    # Rows of (label, callback_data); empty when the card has no buttons.
    buttons: tuple[tuple[tuple[str, str], ...], ...]


# Budget per header line, in UTF-16 units, newline included. Values (numbers,
# codes) are short; only client and model text is ever cut.
_LINE_UNITS = (110, 60, 80, 60, 60, 90, 80, 40, 50, 90)


def clip_units(text: str, units: int) -> str:
    """``text`` on one line within ``units`` UTF-16 units, cut with an ellipsis.

    Line breaks become spaces so client text cannot forge card lines, and a cut
    never falls inside a surrogate pair.
    """
    flat = " ".join(text.split())
    if utf16_length(flat) <= units:
        return flat
    kept: list[str] = []
    used = utf16_length(ELLIPSIS)
    for char in flat:
        size = utf16_length(char)
        if used + size > units:
            break
        kept.append(char)
        used += size
    return "".join(kept) + ELLIPSIS


def render(view: CardView, tokens: dict[Action, str] | None) -> Card:
    """The card text and buttons; ``tokens`` None renders a card without buttons.

    Raises ``ValueError`` for a proposal over the cap or a callback over 64
    bytes (both prevented upstream; a card must never be cut silently).
    """
    if utf16_length(view.text) > MAX_PROPOSAL_UNITS:
        raise ValueError("the proposal is longer than a card can show")
    lines = [
        clip_units(line, units - 1)
        for line, units in zip(_header_lines(view), _LINE_UNITS, strict=True)
    ]
    if view.note is not None:
        lines.append(clip_units(f"Status: {view.note.value}", NOTE_UNITS - 1))
    lines.append(f"--- Proposal (rev {view.rev}) ---")
    text = "\n".join(lines) + "\n" + view.text
    if utf16_length(text) > MAX_MESSAGE_UNITS:
        raise ValueError("the card is longer than Telegram allows")
    return Card(text=text, buttons=_buttons(tokens))


def _header_lines(view: CardView) -> list[str]:
    cur = view.currency
    avg = "no average" if view.bid_avg is None else f"avg {_money(view.bid_avg)} {cur}"
    kind = "hourly rate" if view.project_type == "hourly" else "fixed"
    return [
        f"Project: {view.title} (#{view.project_id})",
        f"Fit {view.fit_score}/100 | Competition: {view.bid_count} bids, {avg}",
        _client_line(view.client),
        f"Budget: {_money(view.budget_min)} to {_money(view.budget_max)} {cur} ({kind})",
        _worth_line(view),
        f"Suggested: {_money(view.amount)} {cur} in {view.period_days} days | "
        f"Floor: {_money(view.floor)} {cur} | Adjusted by policy: {_yes(view.adjusted)}",
        f"Risks: {'; '.join(view.risks) or 'none'}",
        f"Injection signals: {', '.join(view.injection_signals) or 'none'}",
        f"Check warnings: {', '.join(view.warnings) or 'none'}",
        f"Why this price: {view.price_rationale}",
    ]


def _client_line(client: ClientView | None) -> str:
    if client is None:
        return "Client: unknown"
    parts = [client.name or "unnamed", client.country or "country unknown"]
    if client.rating is not None:
        parts.append(f"rating {client.rating} ({client.review_count or 0})")
    if client.payment_verified is not None:
        parts.append("payment verified" if client.payment_verified else "payment not verified")
    return "Client: " + " | ".join(parts)


def _worth_line(view: CardView) -> str:
    worth = "Estimated worth: unknown"
    if view.worth_low is not None and view.worth_high is not None:
        worth = (
            f"Estimated worth: {_money(view.worth_low)} to {_money(view.worth_high)} "
            f"{view.currency}"
        )
    if view.hours_low is not None and view.hours_high is not None:
        worth += f" ({view.hours_low} to {view.hours_high} h)"
    return worth


def _buttons(tokens: dict[Action, str] | None) -> tuple[tuple[tuple[str, str], ...], ...]:
    if tokens is None:
        return ()
    rows: list[tuple[tuple[str, str], ...]] = []
    for row in BUTTON_ROWS:
        buttons: list[tuple[str, str]] = []
        for action in row:
            data = CALLBACK_PREFIX + tokens[action]
            if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
                raise ValueError("a button's callback data is over 64 bytes")
            buttons.append((BUTTON_LABELS[action], data))
        rows.append(tuple(buttons))
    return tuple(rows)


def _money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"
