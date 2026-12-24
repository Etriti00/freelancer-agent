"""Submit one approved bid (spec section 5, submit protocol).

Until the bid is sent, everything that speaks against it either puts the draft back to
approved, so that the hourly run tries again, or cancels it. Once it is sent, only what
Freelancer answered counts: an unclear answer is left as unknown, and the hourly run
settles it by looking for the bid.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, assert_never

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.money import from_minor
from freelancer_agent.domain.pricing_policy import may_still_send
from freelancer_agent.domain.schedule import local_day_start
from freelancer_agent.domain.transitions import DraftStatus, Reason
from freelancer_agent.freelancer.bids import (
    BidSender,
    NotSent,
    Placed,
    Refused,
    SendResult,
    Unknown,
)
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.freelancer.mapping import UnusableProjectError, pricing_context
from freelancer_agent.freelancer.schemas import Bid, BidPage, Project
from freelancer_agent.pipeline.cards import CardResult, CardsService
from freelancer_agent.pipeline.discover import (
    ALLOWANCE_WINDOW,
    AllowanceUnknownError,
    bid_limit,
    bids_left,
)
from freelancer_agent.pipeline.reconcile import (
    OPEN_PROJECT,
    ReconcileReader,
    api_code,
    placed_since,
)
from freelancer_agent.store.repository import StoreError
from freelancer_agent.store.submits import Claim, ClaimRefusal, SubmitRepository
from freelancer_agent.telegram.render import StatusNote

_SETTLE: Final = "settle:store:"


class Lost(StrEnum):
    """The claim ended while this job held it; whoever judged it stands."""

    CLAIM_LOST = "claim_lost"


@dataclass(frozen=True, slots=True)
class Submitted:
    """What one submit did, for the log and the owner's alert; codes and ids only."""

    outcome: Reason | ClaimRefusal | Lost
    project_id: int | None = None
    # Freelancer's answer to a bid it refused.
    answer: str | None = None
    faults: tuple[str, ...] = ()
    # Why the card does not show how it ended, and what it should say.
    card_problem: str | None = None
    unshown: StatusNote | None = None

    @property
    def not_saved(self) -> bool:
        """The database does not hold how this job ended."""
        return self.outcome is Lost.CLAIM_LOST or any(
            code.startswith(_SETTLE) for code in self.faults
        )


_TEXTS: Final[Mapping[Reason, str]] = {
    Reason.API_REJECTED: "Freelancer refused it ({answer}). It is not tried again.",
    Reason.APPROVAL_MISMATCH: (
        "cancelled and not sent, because the text or price in the database is not what you"
        " approved. Check who can write to the database."
    ),
    Reason.PRICE_POLICY: (
        "cancelled and not sent, because the project changed and your price is not allowed now."
    ),
    Reason.OUTCOME_UNKNOWN: (
        "Freelancer did not confirm it, so it may or may not have arrived."
        " It is checked again soon. Do not bid by hand."
    ),
}


def submit_text(done: Submitted) -> str | None:
    """What the owner must be told in a message of its own; None if the card says it all."""
    if done.not_saved:
        return (
            "not sure if it was sent, and the result was not saved."
            " It is checked again soon. Do not bid by hand."
        )
    if "preflight:401" in done.faults:
        return (
            "not sent, because Freelancer rejected the token. Rotate it, then it is tried"
            " again. The approval may expire."
        )
    text = _TEXTS.get(done.outcome) if isinstance(done.outcome, Reason) else None
    if text is not None:
        return text.format(answer=done.answer)
    if done.unshown is not None:
        return f"{done.unshown.value}. The card could not be changed."
    return None


@dataclass(frozen=True, slots=True)
class _End:
    target: DraftStatus
    reason: Reason
    note: StatusNote
    remote_id: int | None = None
    fault: str | None = None
    answer: str | None = None


def _again(reason: Reason, note: StatusNote, fault: str | None = None) -> _End:
    return _End(DraftStatus.APPROVED, reason, note, fault=fault)


def _not_now(fault: str) -> _End:
    return _again(Reason.PREFLIGHT_TRANSIENT, StatusNote.NOT_SENT_YET, fault)


def _never(reason: Reason, note: StatusNote) -> _End:
    return _End(DraftStatus.CANCELLED, reason, note)


class Submitter:
    def __init__(  # noqa: PLR0913
        self,
        repo: SubmitRepository,
        reader: ReconcileReader,
        sender: BidSender,
        cards: CardsService,
        config: AppConfig,
        *,
        clock: Callable[[], datetime],
    ) -> None:
        self._repo = repo
        self._reader = reader
        self._sender = sender
        self._cards = cards
        self._config = config
        self._clock = clock

    def submit(self, draft_id: str) -> Submitted:
        """At most one bid for this draft. The caller has checked the switches."""
        claim = self._repo.claim(draft_id, timedelta(hours=self._config.caps.draft_ttl_hours))
        if isinstance(claim, ClaimRefusal):
            return Submitted(claim)
        return self._finish(claim, self._attempt(claim))

    def _attempt(self, claim: Claim) -> _End:
        if claim.bid.content_hash() != claim.approved_hash:
            return _never(Reason.APPROVAL_MISMATCH, StatusNote.APPROVAL_MISMATCH)
        try:
            bidder_id, objection = self._preflight(claim)
        except (FreelancerApiError, AllowanceUnknownError, StoreError) as error:
            return _not_now(_code("preflight", error))
        if objection is not None:
            return objection
        try:
            sent = self._sender.send(claim.bid, bidder_id, lambda: self._repo.may_send(claim))
        except StoreError as error:
            # Only the check of the claim asks the database, and it comes before the request.
            return _not_now(_code("fence", error))
        return _judge(sent)

    def _preflight(self, claim: Claim) -> tuple[int, _End | None]:
        """The owner's Freelancer id, and what speaks against sending now."""
        user = self._reader.get_self()
        # All bids, not only those on this project: a filter the API did not apply as
        # expected would look like proof that there is none.
        bids = self._reader.own_bids(user.id)
        project = self._reader.get_project(claim.project_id)
        return user.id, (
            _already_there(claim, bids.bids)
            or self._not_allowed(claim, project)
            or self._too_many(claim, bid_limit(user, self._config), bids)
            # Last, so that a pause of this very moment still counts.
            or self._paused()
        )

    def _not_allowed(self, claim: Claim, project: Project) -> _End | None:
        if project.status != OPEN_PROJECT:
            return _never(Reason.PROJECT_CLOSED, StatusNote.PROJECT_CLOSED)
        bid = claim.bid
        try:
            # 30 an hour must never go out as 30 for everything, nor the other way round.
            allowed = project.type == claim.project_type and may_still_send(
                from_minor(bid.amount_minor),
                currency=bid.currency,
                floor=from_minor(bid.floor_minor),
                ceiling=from_minor(bid.ceiling_minor),
                est_hours_low=claim.hours_low_clamped or Decimal(0),
                ctx=pricing_context(project),
                pricing=self._config.pricing,
            )
        except UnusableProjectError:
            allowed = False
        return None if allowed else _never(Reason.PRICE_POLICY, StatusNote.PRICE_POLICY)

    def _too_many(self, claim: Claim, limit: int, bids: BidPage) -> _End | None:
        now = self._clock()
        others = self._repo.other_submits(
            claim,
            day_start=local_day_start(now, self._config),
            placed_since=now - ALLOWANCE_WINDOW,
        )
        # Another job may have placed its bid after ``bids`` were read.
        unseen = others.placed - {bid.id for bid in bids.bids}
        caps = self._config.caps
        if (
            bids_left(limit, bids, now) - others.unsettled - len(unseen)
            <= caps.bids_kept_in_reserve
        ):
            return _again(Reason.NO_BIDS_LEFT, StatusNote.NO_BIDS_LEFT)
        if others.today >= caps.max_drafts_per_day:
            return _again(Reason.CAPS_REACHED, StatusNote.CAPS_REACHED)
        return None

    def _paused(self) -> _End | None:
        if self._repo.runtime_state().paused:
            return _again(Reason.KILL_SWITCH, StatusNote.PAUSED)
        return None

    def _finish(self, claim: Claim, end: _End) -> Submitted:
        faults = [end.fault] if end.fault is not None else []
        try:
            kept = self._repo.settle(claim, end.target, end.reason, remote_id=end.remote_id)
        except StoreError as error:
            # The claim stays open, and the hourly run finds out what became of it.
            faults.append(f"{_SETTLE}{error.sqlstate}")
            return Submitted(end.reason, claim.project_id, end.answer, tuple(faults))
        if not kept:
            return Submitted(Lost.CLAIM_LOST, claim.project_id, end.answer, tuple(faults))
        problem = self._show(claim, end.note)
        note = end.note if problem is not None else None
        return Submitted(end.reason, claim.project_id, end.answer, tuple(faults), problem, note)

    def _show(self, claim: Claim, note: StatusNote) -> str | None:
        try:
            shown = self._cards.close(claim.draft_id, note)
        except StoreError as error:
            return f"store:{error.sqlstate}"
        return None if shown.result is CardResult.CLOSED else shown.detail or shown.result.value


def _code(step: str, error: FreelancerApiError | AllowanceUnknownError | StoreError) -> str:
    match error:
        case FreelancerApiError():
            return api_code(step, error)
        case StoreError():
            return f"{step}:store:{error.sqlstate}"
        case AllowanceUnknownError():
            return f"{step}:allowance_unknown"


def _already_there(claim: Claim, bids: tuple[Bid, ...]) -> _End | None:
    """A bid of the owner's on the project: never a second one.

    One they retracted before they approved this draft is no longer in the way.
    """
    mine = [bid for bid in bids if bid.project_id == claim.project_id]
    ours = [bid for bid in mine if placed_since(claim.approved_at, bid)]
    counting = ours or [bid for bid in mine if not bid.retracted]
    if not counting:
        return None
    newest = max(counting, key=lambda bid: bid.time_submitted)
    note = StatusNote.SUBMITTED if ours else StatusNote.ALREADY_BID
    return _End(DraftStatus.SUBMITTED, Reason.OWN_BID_FOUND, note, remote_id=newest.id)


def _judge(sent: SendResult) -> _End:
    match sent:
        case Placed():
            return _End(
                DraftStatus.SUBMITTED,
                Reason.BID_PLACED,
                StatusNote.SUBMITTED,
                remote_id=sent.bid_id,
            )
        case Refused():
            answer = str(sent.status) if sent.code is None else f"{sent.status}:{sent.code}"
            return _End(DraftStatus.FAILED, Reason.API_REJECTED, StatusNote.REFUSED, answer=answer)
        case Unknown():
            return _End(DraftStatus.SUBMIT_UNKNOWN, Reason.OUTCOME_UNKNOWN, StatusNote.UNCONFIRMED)
        case NotSent():
            return _not_now("not_sent")
        case _:
            assert_never(sent)
