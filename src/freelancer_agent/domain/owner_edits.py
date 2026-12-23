"""Turn what the owner typed into the next revision of a draft, or refuse it. Pure.

A price is checked against the limits stored with the draft, never against new ones, so
the card, this check and the submit use the same numbers (ADR 0006). An edit approves
nothing: the owner still has to tap Approve on the card that shows the new values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Final

from freelancer_agent.domain.content_hash import ApprovedContent, normalize_text
from freelancer_agent.domain.money import MINOR_PER_UNIT, from_minor
from freelancer_agent.domain.pricing_policy import (
    MAX_PERIOD_DAYS,
    MIN_PERIOD_DAYS,
    OwnerPriceVerdict,
    check_owner_price,
)
from freelancer_agent.domain.proposal_checks import AllowedLink, ProposalIssue, check_proposal

# "450", "450 7", "450.50 7" or "450,50 7"; a point or comma before three digits
# matches nothing.
_PRICE: Final = re.compile(r"([0-9]{1,8})(?:[.,]([0-9]{1,2}))?(?:[ \t\n]+([0-9]{1,3}))?")
# "1 200" could be 1200 as well as 1 for 200 days. "1.00 200" is clear.
_THOUSANDS: Final = re.compile(r"[0-9]{1,3}[ \t\n]+[0-9]{3}")


@dataclass(frozen=True, slots=True)
class BidRevision:
    """What the owner may change of a bid, with the limits it was written under."""

    project_id: int
    draft_id: str
    rev: int
    amount_minor: int
    currency: str
    period_days: int
    text: str = field(repr=False)
    floor_minor: int
    ceiling_minor: int

    def content_hash(self) -> str:
        return ApprovedContent(
            kind="bid",
            target_id=self.project_id,
            draft_id=self.draft_id,
            rev=self.rev,
            amount=from_minor(self.amount_minor),
            currency=self.currency,
            period_days=self.period_days,
            text=self.text,
        ).content_hash()


class EditProblem(StrEnum):
    NOT_A_PRICE = "not_a_price"
    BELOW_FLOOR = "below_floor"
    ABOVE_CEILING = "above_ceiling"
    BAD_PERIOD = "bad_period"
    BAD_TEXT = "bad_text"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class EditRefusal:
    problem: EditProblem
    # Why the text was refused.
    issue: ProposalIssue | None = None


_LIMITS: Final = {
    OwnerPriceVerdict.REFUSE_BELOW_FLOOR: EditProblem.BELOW_FLOOR,
    OwnerPriceVerdict.REFUSE_ABOVE_CEILING: EditProblem.ABOVE_CEILING,
}


def edit_price(current: BidRevision, typed: str) -> BidRevision | EditRefusal:
    """``typed`` is the new price, and the days if they change too."""
    typed = typed.strip()
    match = _PRICE.fullmatch(typed)
    if match is None or _THOUSANDS.fullmatch(typed):
        return EditRefusal(EditProblem.NOT_A_PRICE)
    whole, cents, days = match.groups()
    amount = int(whole) * MINOR_PER_UNIT + int((cents or "0").ljust(2, "0"))
    period = current.period_days if days is None else int(days)
    if not MIN_PERIOD_DAYS <= period <= MAX_PERIOD_DAYS:
        return EditRefusal(EditProblem.BAD_PERIOD)
    verdict = check_owner_price(
        from_minor(amount), from_minor(current.floor_minor), from_minor(current.ceiling_minor)
    )
    if verdict is not OwnerPriceVerdict.ACCEPT:
        return EditRefusal(_LIMITS[verdict])
    if (amount, period) == (current.amount_minor, current.period_days):
        return EditRefusal(EditProblem.UNCHANGED)
    return replace(current, rev=current.rev + 1, amount_minor=amount, period_days=period)


def edit_text(
    current: BidRevision, typed: str, allowed_links: tuple[AllowedLink, ...]
) -> BidRevision | EditRefusal:
    """The whole new proposal. Checked in the form it is stored in, like every other."""
    text = normalize_text(typed).strip()
    issues = check_proposal(text, allowed_links).issues
    if issues:
        return EditRefusal(EditProblem.BAD_TEXT, issues[0])
    if text == current.text:
        return EditRefusal(EditProblem.UNCHANGED)
    return replace(current, rev=current.rev + 1, text=text)
