"""Reconcile: bring every unfinished bid draft back on track (spec 4.5 step 2).

Runs at the start of each hourly run, before anything new is drafted, and never
submits a bid itself:

1. a submit that died after its claim is recovered. Its outcome is unknown until
   the owner's bids are read: the bid is there (submitted), or it is not and the
   draft goes back to approved, once. Neither is decided while the submit could
   still arrive. An outcome that stays unreadable is
   reported every run and fails after the draft lifetime;
2. drafts the owner or the submit left too long expire, and drafts whose project
   closed are cancelled; their cards say so and lose their buttons. A draft of a
   reply, which nothing here makes, is cancelled and reported;
3. approved drafts whose submit run was lost get a new one, in its own process,
   unless the kill switch is on. The switch stops nothing else here: it never
   cancels a draft and never stops one from ageing out;
4. waiting drafts without a usable card get one.

Each draft stands alone: a failure on one is reported and the rest go on.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Protocol

from freelancer_agent.config import AppConfig
from freelancer_agent.domain.transitions import (
    MAX_UNKNOWN_RECOVERIES,
    DraftStatus,
    InvalidTransitionError,
    Reason,
)
from freelancer_agent.freelancer.client import FreelancerApiError
from freelancer_agent.freelancer.schemas import Bid, BidPage, Project, SelfUser
from freelancer_agent.pipeline.cards import CardOutcome, CardsService
from freelancer_agent.store.repository import OpenDraft, Repository, StoreError
from freelancer_agent.telegram.render import StatusNote

# Bounds the API calls of one pass. Approved drafts are checked first; the submit
# preflight checks the project again, so a draft left out is only found out later.
MAX_PROJECT_CHECKS: Final = 40
# Each failed read has already been retried, so this many in a row mean the API is
# down, and going on would only use up the job's time. A missing or unreadable
# project is that draft's own problem and does not count.
MAX_FAILED_READS: Final = 3
_OUTAGE: Final = frozenset({"unavailable", "403", "429"})
# How far Freelancer's clock may be behind ours when a bid is matched to an approval.
CLOCK_MARGIN: Final = timedelta(minutes=5)
# The status of a project that still takes bids.
OPEN_PROJECT: Final = "active"
_NOTES: Final = {
    Reason.DRAFT_TTL: StatusNote.EXPIRED,
    Reason.APPROVAL_EXPIRED: StatusNote.EXPIRED,
    Reason.PROJECT_CLOSED: StatusNote.PROJECT_CLOSED,
    Reason.OWN_BID_FOUND: StatusNote.SUBMITTED,
}


class ReconcileReader(Protocol):
    def get_self(self) -> SelfUser: ...

    def get_project(self, project_id: int) -> Project: ...

    def own_bids(self, bidder_id: int) -> BidPage: ...


@dataclass(frozen=True, slots=True)
class Moved:
    draft_id: str
    project_id: int
    target: DraftStatus
    reason: Reason


@dataclass(slots=True)
class Reconciled:
    """What one pass did, for the run record and the owner's alerts; codes and ids only."""

    moved: list[Moved] = field(default_factory=list[Moved])
    # Projects whose approved bid the owner must look at on Freelancer: it could not
    # be confirmed or ruled out, or it was not placed and will not be tried again.
    unconfirmed: list[int] = field(default_factory=list[int])
    # Drafts a new submit run was started for.
    dispatched: list[str] = field(default_factory=list[str])
    cards: list[CardOutcome] = field(default_factory=list[CardOutcome])
    # Codes of failures that left something for the next run.
    faults: list[str] = field(default_factory=list[str])


class Reconciler:
    def __init__(
        self,
        repo: Repository,
        reader: ReconcileReader,
        cards: CardsService,
        start_submit: Callable[[str], str | None],
        config: AppConfig,
    ) -> None:
        """``start_submit`` starts one submit run and returns None, or a code if it failed."""
        self._repo = repo
        self._reader = reader
        self._cards = cards
        self._start_submit = start_submit
        self._ttl = timedelta(hours=config.caps.draft_ttl_hours)

    def run(self, *, submits_allowed: bool, done: Reconciled | None = None) -> Reconciled:
        """``done`` is filled as the pass goes, so it survives a pass that breaks off."""
        done = Reconciled() if done is None else done
        self._mark_stalled(done)
        # Read again after each step: a step acts on what the one before left.
        self._resolve_unknown(done)
        self._retire(done)
        self._cancel_replies(done)
        self._settle_rejected(done)
        if submits_allowed:
            self._dispatch(done)
        endings = [(m.draft_id, _NOTES[m.reason]) for m in done.moved if m.reason in _NOTES]
        self._cards.show_pending(endings=endings, done=done.cards)
        return done

    def _open(self, *statuses: DraftStatus) -> list[OpenDraft]:
        return [d for d in self._repo.open_bid_drafts(self._ttl) if d.status in statuses]

    def _mark_stalled(self, done: Reconciled) -> None:
        for draft in self._open(DraftStatus.SUBMITTING):
            if draft.stalled:
                self._move(done, draft, DraftStatus.SUBMIT_UNKNOWN, Reason.OUTCOME_UNKNOWN)

    def _resolve_unknown(self, done: Reconciled) -> None:
        unknown = self._open(DraftStatus.SUBMIT_UNKNOWN)
        if not unknown:
            return
        user: SelfUser | None = None
        try:
            user = self._reader.get_self()
            # All bids, not only those on these projects: a filter the API did not
            # apply as expected would look like proof that no bid exists.
            bids = self._reader.own_bids(user.id).bids
        except FreelancerApiError as error:
            if error.code == "401" or (user is None and error.code == "403"):
                raise  # The token is refused: nothing may be decided or started.
            done.faults.append(api_code("own_bids", error))
            # The others may still settle by themselves; nothing to look at yet.
            for draft in [draft for draft in unknown if draft.stalled]:
                done.unconfirmed.append(draft.project_id)
                if draft.lapsed:
                    self._move(done, draft, DraftStatus.FAILED, Reason.OUTCOME_UNKNOWN)
            return
        for draft in unknown:
            placed = _bid_on(draft.project_id, bids)
            if placed is not None and placed_since(draft.approved_at, placed):
                self._move(
                    done, draft, DraftStatus.SUBMITTED, Reason.OWN_BID_FOUND, remote_id=placed.id
                )
            elif not draft.stalled:
                continue  # Its submit may still arrive, so no bid proves nothing yet.
            elif draft.unknown_recoveries >= MAX_UNKNOWN_RECOVERIES:
                self._give_up(done, draft, Reason.RETRY_EXHAUSTED)
            elif placed is not None or not self._move(
                done, draft, DraftStatus.APPROVED, Reason.PROVEN_ABSENT
            ):
                # An older bid of the owner's is in the way, or the approval no
                # longer covers the draft: only the owner can say what to do.
                self._give_up(done, draft, Reason.OUTCOME_UNKNOWN)

    def _give_up(self, done: Reconciled, draft: OpenDraft, reason: Reason) -> None:
        done.unconfirmed.append(draft.project_id)
        self._move(done, draft, DraftStatus.FAILED, reason)

    def _retire(self, done: Reconciled) -> None:
        """Expire what waited too long and cancel what can no longer be bid on."""
        # Approved first: those are the bids the owner is counting on. Then the
        # runner's own, so that laptop drafts cannot use up the checks.
        idle = self._open(DraftStatus.APPROVED, DraftStatus.AWAITING_APPROVAL)
        idle.sort(key=lambda d: (d.status is not DraftStatus.APPROVED, not d.from_runner))
        for draft in idle:
            if draft.lapsed and draft.status is DraftStatus.APPROVED:
                self._move(done, draft, DraftStatus.CANCELLED, Reason.APPROVAL_EXPIRED)
            elif draft.lapsed:
                self._move(done, draft, DraftStatus.EXPIRED, Reason.DRAFT_TTL)
        failed_reads = 0
        for draft in [draft for draft in idle if not draft.lapsed][:MAX_PROJECT_CHECKS]:
            try:
                project = self._reader.get_project(draft.project_id)
            except FreelancerApiError as error:
                if error.code == "401":
                    raise  # Unlike a 403, which can be about this one project.
                # Not proof that it closed: the draft keeps its status.
                done.faults.append(api_code("project", error))
                if error.code in _OUTAGE or error.code.startswith("5"):
                    failed_reads += 1
                    if failed_reads == MAX_FAILED_READS:
                        return
                continue
            failed_reads = 0
            if project.status != OPEN_PROJECT:
                self._move(done, draft, DraftStatus.CANCELLED, Reason.PROJECT_CLOSED)

    def _cancel_replies(self, done: Reconciled) -> None:
        """A fault for each, so that the owner hears of it: only somebody who holds the
        laptop's login can have made one."""
        try:
            done.faults.extend(["draft:reply"] * self._repo.cancel_replies())
        except StoreError as error:
            if error.sqlstate is None:
                raise  # The connection is gone: nothing after this can work.
            done.faults.append(f"store:{error.sqlstate}")

    def _settle_rejected(self, done: Reconciled) -> None:
        try:
            self._repo.settle_rejected()
        except StoreError as error:
            if error.sqlstate is None:
                raise  # The connection is gone: nothing after this can work.
            done.faults.append(f"store:{error.sqlstate}")

    def _dispatch(self, done: Reconciled) -> None:
        for draft in self._open(DraftStatus.APPROVED):
            if not draft.overdue or draft.lapsed:
                continue
            code = self._start_submit(draft.draft_id)
            if code is not None:
                # The others would fail the same way; the next run tries again.
                done.faults.append(f"dispatch:{code}")
                return
            done.dispatched.append(draft.draft_id)

    def _move(
        self,
        done: Reconciled,
        draft: OpenDraft,
        target: DraftStatus,
        reason: Reason,
        *,
        remote_id: int | None = None,
    ) -> bool:
        """False only if the status machine refuses the move for this draft."""
        try:
            moved = self._repo.move_draft(draft, target, reason, remote_id=remote_id)
        except InvalidTransitionError:
            done.faults.append(f"transition:{reason.value}")
            return False
        except StoreError as error:
            if error.sqlstate is None:
                raise  # The connection is gone: nothing after this can work.
            done.faults.append(f"store:{error.sqlstate}")
            return True
        if moved:  # Otherwise someone else moved it since it was read.
            done.moved.append(Moved(draft.draft_id, draft.project_id, target, reason))
        return True


def _bid_on(project_id: int, bids: Iterable[Bid]) -> Bid | None:
    """The owner's newest bid on the project. A retracted one counts: it was placed,
    and placing it again would overrule the owner."""
    return max(
        (bid for bid in bids if bid.project_id == project_id),
        key=lambda bid: bid.time_submitted,
        default=None,
    )


def placed_since(approved_at: datetime | None, bid: Bid) -> bool:
    """Whether a submit of the draft approved then could have placed this bid: one from before
    the approval, retracted perhaps, says nothing about them. Not measured from the
    claim, since a retry has a new one and the first submit's bid may show up late."""
    return approved_at is None or bid.time_submitted >= (approved_at - CLOCK_MARGIN).timestamp()


def api_code(call: str, error: FreelancerApiError) -> str:
    return f"{call}:{error.code}"
