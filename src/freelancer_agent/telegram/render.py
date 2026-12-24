"""The owner's approval card: plain text and buttons (spec 4.6). Pure.

The card is sent as plain text with no parse mode, so nothing in client or
model text can become markup and nothing needs escaping. Lengths are measured
in UTF-16 code units, the stricter reading of Telegram's 4096 character limit.

What code knows is never cut: ids, amounts, counts, flags, the status note and
every injection signal and check warning (both are fixed sets of codes). Each
line starts with those facts; only the text that clients or models wrote
(title, client name and country, risks, price rationale) is cut, with an
ellipsis, to share whatever room the proposal leaves. The proposal is shown in
full between fixed opening and closing markers, and a proposal with a line
posing as either marker is refused (and blocked earlier by the proposal
checks), so its last lines cannot pose as card notes: the owner approves
exactly the text that will be sent.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from freelancer_agent.domain.injection_heuristics import InjectionSignal
from freelancer_agent.domain.proposal_checks import (
    MAX_PROPOSAL_UNITS,
    ProposalWarning,
    could_forge_card_frame,
)
from freelancer_agent.domain.text_scan import utf16_length

MAX_MESSAGE_UNITS = 4096
ELLIPSIS = "\u2026"
END_MARKER = "--- End of proposal ---"
NOT_ANALYSED = "not analysed"
TEST_NOTICE = "TEST RUN: these buttons do nothing"
# Starts with no CALLBACK_PREFIX, so nothing can take it for an approval token.
_TEST_CALLBACK = "test"


class StatusNote(StrEnum):
    """Fixed notes added when a card is edited after the fact."""

    APPROVED = "Approved"
    SUBMITTED = "Submitted"
    PROJECT_CLOSED = "Project closed"
    ALREADY_BID = "You already bid"
    NO_BIDS_LEFT = "No bids left, not sent yet, reserve kept"
    DRAFT_CHANGED = "This draft changed"
    EXPIRED = "Expired"
    REJECTED = "Rejected"
    PRICE_POLICY = "Price no longer allowed, draft cancelled"
    APPROVAL_MISMATCH = "Not what you approved, draft cancelled"
    REFUSED = "Freelancer refused the bid"
    UNCONFIRMED = "Maybe sent, checked again soon. Do not bid again"
    NOT_SENT_YET = "Not sent yet, will try again soon"
    CAPS_REACHED = "Daily limit reached, not sent yet, may expire"
    PAUSED = "Paused, not sent yet. Resume to send it"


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
# Shares of the free text room; every free value keeps at least MIN_FREE_UNITS.
_TITLE, _CLIENT, _RISKS, _RATIONALE = 3, 2, 3, 3
MIN_FREE_UNITS = 12


@dataclass(frozen=True, slots=True)
class ClientView:
    name: str | None
    country: str | None
    rating: Decimal | None
    review_count: int | None
    payment_verified: bool | None


@dataclass(frozen=True, slots=True)
class CardView:
    """Everything one card shows; amounts are decimals in the project currency.

    ``fit_score``, ``risks`` and ``injection_signals`` are None when the draft
    has no analysis (an MCP draft, or one whose analysis was purged): the card
    then says so instead of showing empty, clean looking lists.
    ``injection_flag`` is the draft's own flag, shown even without signals.
    ``policy_verified`` is false when the floor and the adjustments were
    written outside the trust boundary (an MCP revision). ``budget_max`` is None
    for an open budget.
    """

    project_id: int
    title: str
    project_type: str
    currency: str
    fit_score: int | None
    bid_count: int
    bid_avg: Decimal | None
    client: ClientView | None
    budget_min: Decimal
    budget_max: Decimal | None
    worth_low: Decimal | None
    worth_high: Decimal | None
    hours_low: Decimal | None
    hours_high: Decimal | None
    amount: Decimal
    period_days: int
    floor: Decimal
    policy_verified: bool
    adjusted: bool
    risks: tuple[str, ...] | None
    injection_signals: tuple[InjectionSignal, ...] | None
    injection_flag: bool
    warnings: tuple[ProposalWarning, ...]
    price_rationale: str
    rev: int
    text: str
    note: StatusNote | None = None
    # A dry run: the card says so, and its buttons carry no token.
    test: bool = False


@dataclass(frozen=True, slots=True)
class Card:
    text: str
    # Rows of (label, callback_data); empty when the card has no buttons.
    buttons: tuple[tuple[tuple[str, str], ...], ...]


@dataclass(frozen=True, slots=True)
class _Line:
    """Facts written by code, then optional free text that may be cut."""

    facts: str
    free: str | None = None
    share: int = 0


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

    Raises ``ValueError`` for a proposal over the cap, a proposal line posing as
    a card marker, or a callback over 64 bytes (all prevented upstream by the
    proposal checks; a card must never be cut or framed wrongly in silence).
    """
    if utf16_length(view.text) > MAX_PROPOSAL_UNITS:
        raise ValueError("the proposal is longer than a card can show")
    if could_forge_card_frame(view.text):
        raise ValueError("the proposal contains a line posing as a card marker")
    lines = _lines(view)
    opening = f"--- Proposal (rev {view.rev}) ---"
    fixed = [line.facts for line in lines] + [opening, view.text, END_MARKER]
    # Every part ends with a newline except the last one.
    room = MAX_MESSAGE_UNITS - sum(utf16_length(part) for part in fixed) - (len(fixed) - 1)
    shares = sum(line.share for line in lines)
    header = [
        line.facts
        if line.free is None
        else line.facts + clip_units(line.free, max(MIN_FREE_UNITS, room * line.share // shares))
        for line in lines
    ]
    text = "\n".join([*header, opening, view.text, END_MARKER])
    if utf16_length(text) > MAX_MESSAGE_UNITS:
        raise ValueError("the card is longer than Telegram allows")
    return Card(text=text, buttons=_buttons(tokens))


def _lines(view: CardView) -> list[_Line]:
    cur = view.currency
    avg = "no average" if view.bid_avg is None else f"avg {_money(view.bid_avg)} {cur}"
    kind = "hourly rate" if view.project_type == "hourly" else "fixed"
    fit = NOT_ANALYSED if view.fit_score is None else f"{view.fit_score}/100"
    policy_note = "" if view.policy_verified else " (unverified)"
    budget = (
        f"from {_money(view.budget_min)}"
        if view.budget_max is None
        else f"{_money(view.budget_min)} to {_money(view.budget_max)}"
    )
    risks = (
        _Line(f"Risks: {NOT_ANALYSED}")
        if view.risks is None
        else _Line(f"Risks ({len(view.risks)}): ", "; ".join(view.risks) or "none", _RISKS)
    )
    lines = [
        _Line(f"Project #{view.project_id}: ", view.title, _TITLE),
        _Line(f"Fit {fit} | Competition: {view.bid_count} bids, {avg}"),
        _client_line(view.client),
        _Line(f"Budget: {budget} {cur} ({kind})"),
        _Line(_worth(view)),
        _Line(
            f"Suggested: {_money(view.amount)} {cur} in {view.period_days} days | "
            f"Floor: {_money(view.floor)} {cur}{policy_note} | "
            f"Adjusted by policy: {_yes(view.adjusted)}{policy_note}"
        ),
        risks,
        _Line(_signals(view)),
        _Line(_codes("Check warnings", view.warnings)),
        _Line("Why this price: ", view.price_rationale, _RATIONALE),
    ]
    if view.test:
        lines.insert(0, _Line(TEST_NOTICE))
    if view.note is not None:
        lines.append(_Line(f"Status: {view.note.value}"))
    return lines


def _client_line(client: ClientView | None) -> _Line:
    if client is None:
        return _Line("Client: unknown")
    facts: list[str] = []
    if client.rating is not None:
        facts.append(f"rating {client.rating} ({client.review_count or 0})")
    if client.payment_verified is not None:
        facts.append("payment verified" if client.payment_verified else "payment not verified")
    name = client.name or "unnamed"
    country = client.country or "country unknown"
    prefix = "Client: " + "".join(f"{fact} | " for fact in facts)
    return _Line(prefix, f"{name} | {country}", _CLIENT)


def _signals(view: CardView) -> str:
    flagged = ", draft flagged" if view.injection_flag else ""
    if view.injection_signals is None:
        return f"Injection signals: {NOT_ANALYSED}{flagged}"
    if view.injection_flag and not view.injection_signals:
        return "Injection signals: none stored, draft flagged"
    return _codes("Injection signals", view.injection_signals)


def _codes(label: str, codes: tuple[StrEnum, ...]) -> str:
    # Codes come from fixed enums, so the full list always fits and is never cut.
    if not codes:
        return f"{label}: none"
    return f"{label} ({len(codes)}): {', '.join(code.value for code in codes)}"


def _worth(view: CardView) -> str:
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


def inert_buttons() -> tuple[tuple[tuple[str, str], ...], ...]:
    """The usual buttons, none of which decides anything."""
    return tuple(
        tuple((BUTTON_LABELS[action], _TEST_CALLBACK) for action in row) for row in BUTTON_ROWS
    )


def _money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"
