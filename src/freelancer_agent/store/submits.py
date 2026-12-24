"""The database side of one submit (spec section 5, submit protocol). Runner only.

A bid is sent at most once per claim. The claim, the fence right before the POST and the
outcome each check the claim time the database stamped: a job that lost its claim can
neither send nor write, and one that is too late cannot send.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from freelancer_agent.domain.owner_edits import BidRevision
from freelancer_agent.domain.transitions import (
    DraftStatus,
    Reason,
    TransitionContext,
    check_transition,
)
from freelancer_agent.store.repository import CLAIM_STALLED_AFTER, Repository, require_aware

# A POST may start only this long after its claim. With the 30 seconds it may take, it is
# over long before anybody may judge the claim (CLAIM_STALLED_AFTER).
SEND_WITHIN: Final = timedelta(minutes=3)


class ClaimRefusal(StrEnum):
    """Why nothing was claimed. The draft is left as it was."""

    PAUSED = "paused"
    # No such bid, or it is in any other status, for example submitted before.
    NOT_APPROVED = "not_approved"
    # Approved too long ago; the hourly run cancels it.
    LAPSED = "lapsed"
    # A submit of the last claim may still arrive; the hourly run starts another.
    TOO_FRESH = "too_fresh"


@dataclass(frozen=True, slots=True)
class Claim:
    """One attempt to send what the owner approved."""

    bid: BidRevision
    claimed_at: datetime
    approved_at: datetime
    # The hash the owner's tap stands for; ``bid`` must still have it.
    approved_hash: str
    exchange_rate: Decimal
    hours_low_clamped: Decimal | None
    # What the price was approved for: the whole project, or one hour of it.
    project_type: str
    status: DraftStatus = field(default=DraftStatus.SUBMITTING, init=False)

    @property
    def draft_id(self) -> str:
        return self.bid.draft_id

    @property
    def project_id(self) -> int:
        return self.bid.project_id


@dataclass(frozen=True, slots=True)
class OtherSubmits:
    # Claimed since the owner's midnight, and being sent, sent or possibly sent.
    today: int
    # Their outcome is open: they may cost a bid Freelancer does not show yet.
    unsettled: int
    # Freelancer's ids of the bids placed of late; each one was spent, listed or not.
    placed: frozenset[int]


class SubmitRepository(Repository):
    def claim(self, draft_id: str, ttl: timedelta) -> Claim | ClaimRefusal:
        """Take an approved bid for this job, unless the agent is paused.

        ``ttl`` is how long an approval holds.
        """
        if ttl <= timedelta(0):
            raise ValueError("the approval lifetime must be positive")
        return self._run("claim a draft", lambda: self._claim(draft_id, ttl))

    def _claim(self, draft_id: str, ttl: timedelta) -> Claim | ClaimRefusal:
        self._db.execute(
            "SELECT 1 FROM projects WHERE id = (SELECT project_id FROM drafts WHERE id = %s)"
            " FOR NO KEY UPDATE",
            (draft_id,),
        )
        row = self._db.execute(
            "SELECT (SELECT paused FROM runtime_state),"
            " a.approved_at + %s <= clock_timestamp(),"
            " coalesce(d.claimed_at + %s > clock_timestamp(), false),"
            " d.project_id, d.id::text, r.rev, r.amount_minor, r.currency, r.period_days, r.text,"
            " r.floor_minor, r.ceiling_minor, a.approved_at, a.content_hash,"
            " r.exchange_rate, r.hours_low_clamped, p.type"
            " FROM drafts d JOIN approvals a ON a.draft_id = d.id"
            # What was approved, never what is current.
            " JOIN draft_revisions r ON r.draft_id = a.draft_id AND r.rev = a.rev"
            " JOIN projects p ON p.id = d.project_id"
            " WHERE d.id = %s AND d.kind = 'bid' AND d.status = 'approved'"
            " FOR NO KEY UPDATE OF d",
            (ttl, CLAIM_STALLED_AFTER, draft_id),
        ).fetchone()
        if row is None:
            return ClaimRefusal.NOT_APPROVED
        paused, lapsed, fresh = row[:3]
        if paused is not False:
            return ClaimRefusal.PAUSED
        if lapsed:
            return ClaimRefusal.LAPSED
        if fresh:
            return ClaimRefusal.TOO_FRESH
        bid = BidRevision(*row[3:12])
        check_transition(
            DraftStatus.APPROVED,
            DraftStatus.SUBMITTING,
            Reason.CLAIMED,
            TransitionContext(unknown_recoveries=0, approval_valid=True),
        )
        claimed = self._db.execute(
            "UPDATE drafts SET status = 'submitting', submit_attempts = submit_attempts + 1"
            " WHERE id = %s AND status = 'approved' RETURNING claimed_at",
            (draft_id,),
        ).fetchone()
        if claimed is None:
            return ClaimRefusal.NOT_APPROVED
        claim = Claim(bid, claimed[0], *row[12:])
        details: dict[str, object] = {
            "from": DraftStatus.APPROVED.value,
            "to": DraftStatus.SUBMITTING.value,
            "reason": Reason.CLAIMED.value,
            "rev": bid.rev,
            "claimed_at": claim.claimed_at.astimezone(UTC).isoformat(),
        }
        self._insert_audit("draft_moved", bid.draft_id, bid.project_id, None, details)
        return claim

    def other_submits(
        self, claim: Claim, *, day_start: datetime, placed_since: datetime
    ) -> OtherSubmits:
        """``day_start`` is the owner's last midnight, as for every daily limit."""
        require_aware(day_start, "day_start")
        require_aware(placed_since, "placed_since")
        row = self._run(
            "count the other submits",
            lambda: self._db.execute(
                "SELECT count(*) FILTER (WHERE claimed_at >= %s),"
                " count(*) FILTER (WHERE status <> 'submitted'),"
                " array_agg(submitted_remote_id)"
                "   FILTER (WHERE status = 'submitted' AND claimed_at >= %s)"
                " FROM drafts WHERE kind = 'bid' AND id <> %s"
                " AND status IN ('submitting', 'submit_unknown', 'submitted')",
                (day_start, placed_since, claim.draft_id),
            ).fetchone(),
        )
        if row is None:
            raise LookupError("a count is never empty")
        today, unsettled, placed = row
        return OtherSubmits(today, unsettled, frozenset(placed or ()))

    def may_send(self, claim: Claim) -> bool:
        """The fence: whether this job still holds the draft and is early enough to send.

        Ask right before the POST and at no other time.
        """
        return self._run(
            "fence a submit",
            lambda: (
                self._db.execute(
                    "UPDATE drafts SET status = 'submitting' WHERE id = %s"
                    " AND status = 'submitting' AND claimed_at = %s"
                    " AND clock_timestamp() < claimed_at + %s",
                    (claim.draft_id, claim.claimed_at, SEND_WITHIN),
                ).rowcount
                == 1
            ),
        )

    def settle(
        self, claim: Claim, target: DraftStatus, reason: Reason, *, remote_id: int | None = None
    ) -> bool:
        """Record how the claim ended; False if it is no longer this job's.

        Then somebody else judged it meanwhile, and that stands. ``remote_id`` is the bid
        on Freelancer and belongs to ``submitted`` only.
        """
        if (remote_id is not None) != (target is DraftStatus.SUBMITTED):
            raise ValueError("a submitted draft, and only that, has a remote id")

        def work() -> bool:
            self._db.execute(
                "SELECT 1 FROM projects WHERE id = %s FOR NO KEY UPDATE", (claim.project_id,)
            )
            row = self._db.execute(
                "SELECT unknown_recoveries FROM drafts WHERE id = %s AND status = 'submitting'"
                " AND claimed_at = %s FOR NO KEY UPDATE",
                (claim.draft_id, claim.claimed_at),
            ).fetchone()
            if row is None:
                return False
            valid = claim.bid.content_hash() == claim.approved_hash
            context = TransitionContext(unknown_recoveries=row[0], approval_valid=valid)
            check_transition(DraftStatus.SUBMITTING, target, reason, context)
            self._apply_move(claim, target, reason, claim.bid.rev, remote_id)
            return True

        return self._run("settle a submit", work)
