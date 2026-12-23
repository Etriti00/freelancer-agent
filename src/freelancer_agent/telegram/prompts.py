"""What the owner is asked for an edit, and why an answer was refused. Pure.

Built from numbers and codes only, never from a client's or a model's words. Amounts
are written the way they may be typed: without a thousands separator.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.owner_edits import BidRevision, EditProblem, EditRefusal
from freelancer_agent.domain.pricing_policy import MAX_AMOUNT, MAX_PERIOD_DAYS, MIN_PERIOD_DAYS
from freelancer_agent.domain.proposal_checks import (
    MAX_PROPOSAL_UNITS,
    MIN_PROPOSAL_CHARS,
    ProposalIssue,
)
from freelancer_agent.telegram.render import Action

# Telegram takes 1 to 64 characters as the example in the empty input field.
MAX_EXAMPLE: Final = 64


@dataclass(frozen=True, slots=True)
class Prompt:
    text: str
    # Shown in the empty input field.
    example: str

    def __post_init__(self) -> None:
        if not self.text or not 1 <= len(self.example) <= MAX_EXAMPLE:
            raise ValueError("a prompt needs a text and a short example")


_TEXT_ISSUES: Final = {
    ProposalIssue.EMPTY: "it is empty",
    ProposalIssue.TOO_SHORT: f"it is shorter than {MIN_PROPOSAL_CHARS} characters",
    ProposalIssue.TOO_LONG: (
        f"it is longer than {MAX_PROPOSAL_UNITS} characters, where an emoji counts as two or more"
    ),
    ProposalIssue.HIDDEN_CHARACTERS: (
        "it contains invisible characters. Type it again instead of pasting it"
    ),
    ProposalIssue.PLACEHOLDER: "it still contains a placeholder such as [name]. Fill it in",
    ProposalIssue.DISALLOWED_LINK: "it contains a link that is not on your list. Remove the link",
    ProposalIssue.CONTACT_DETAILS: "it contains an email address or phone number. Remove it",
    ProposalIssue.CARD_MARKER: (
        "a line reads like the end of the proposal on the card. Change that line"
    ),
    ProposalIssue.NON_LATIN_LETTERS: "it contains letters that are not Latin. Replace them",
}


def edit_prompt(action: Action, current: BidRevision) -> Prompt:
    if action is Action.EDIT_PRICE:
        example = f"{from_minor(current.amount_minor)} {current.period_days}"
        return Prompt(
            f"New price for project #{current.project_id}?\n"
            f"Now: {from_minor(current.amount_minor)} {current.currency}"
            f" in {_days(current.period_days)}. {_limits(current)}\n"
            f"Reply with the price, and the days if they change too. For example: {example}",
            example,
        )
    if action is Action.EDIT_TEXT:
        return Prompt(
            f"New text for project #{current.project_id}?\n"
            "Reply with the whole text. It replaces the one on the card.\n"
            f"{MIN_PROPOSAL_CHARS} to {MAX_PROPOSAL_UNITS} characters, no contact details,"
            " and only links from your list.",
            "The whole new text",
        )
    raise ValueError("only the price and the text can be edited")


def refusal_text(refusal: EditRefusal, current: BidRevision) -> str:
    return (
        f"Project #{current.project_id} was not changed: {_reason(refusal, current)}.\n"
        "To try again, reply to the same question message."
    )


def _reason(refusal: EditRefusal, current: BidRevision) -> str:
    match refusal.problem:
        case EditProblem.NOT_A_PRICE:
            return (
                "that is not clear as a price. Write only the price, like 1200 or 1200.50,"
                " or the price and the days, like 1200.50 14. No currency, and no space or"
                " comma for thousands"
            )
        case EditProblem.BELOW_FLOOR:
            return f"the price is below the floor. {_limits(current)[:-1]}"
        case EditProblem.ABOVE_CEILING:
            return f"the price is above the highest allowed. {_limits(current)[:-1]}"
        case EditProblem.BAD_PERIOD:
            return f"the days must be {MIN_PERIOD_DAYS} to {MAX_PERIOD_DAYS}"
        case EditProblem.UNCHANGED:
            return "that is the same as now"
        case EditProblem.BAD_TEXT:
            why = "it cannot be used" if refusal.issue is None else _TEXT_ISSUES[refusal.issue]
            return f"the text was refused because {why}"


def _limits(current: BidRevision) -> str:
    # Whatever is stored, no price above the maximum is accepted.
    low, high = from_minor(current.floor_minor), min(from_minor(current.ceiling_minor), MAX_AMOUNT)
    return f"Allowed: {low:.2f} to {high:.2f} {current.currency}."


def _days(days: int) -> str:
    return "1 day" if days == 1 else f"{days} days"
