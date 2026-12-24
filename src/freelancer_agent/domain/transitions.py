"""Draft status machine (spec section 5). Pure.

Every status change goes through ``check_transition``; a database trigger mirrors
the same table so no role can take a different path. Each allowed edge lists the
reasons that justify it, which keeps these invariants checkable in code:

* The kill switch never cancels or expires anything. Its only effect is to release
  a claim (``submitting -> approved``) before a POST.
* Every move into ``approved`` needs a valid approval: one for the current
  revision whose hash equals the hash recomputed from that stored revision.
* A ``submit_unknown`` draft returns to ``approved`` at most once, and only after
  the bid was proven absent; otherwise it resolves to ``submitted`` or ``failed``.

The context a check needs is a required argument, so a caller cannot forget it
and silently get the permissive behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class DraftStatus(StrEnum):
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    SUBMIT_UNKNOWN = "submit_unknown"
    FAILED = "failed"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class Reason(StrEnum):
    OWNER_APPROVED = "owner_approved"
    OWNER_REJECTED = "owner_rejected"
    # Measured from the draft's creation, while it waits for the owner.
    DRAFT_TTL = "draft_ttl"
    # Measured from the approval, while an approved draft waits to be submitted.
    APPROVAL_EXPIRED = "approval_expired"
    PROJECT_CLOSED = "project_closed"
    BID_EXISTS = "bid_exists"
    # The stored draft cannot be shown honestly (a hash, price, currency or text
    # that submit would refuse), so it is never offered for approval.
    CARD_REFUSED = "card_refused"
    # A draft of a reply, which is never shown to the owner.
    REPLY_NOT_SUPPORTED = "reply_not_supported"
    PRICE_POLICY = "price_policy"
    # The stored revision no longer hashes to what the owner approved: no POST.
    APPROVAL_MISMATCH = "approval_mismatch"
    CLAIMED = "claimed"
    BID_PLACED = "bid_placed"
    OWN_BID_FOUND = "own_bid_found"
    NO_BIDS_LEFT = "no_bids_left"
    CAPS_REACHED = "caps_reached"
    PREFLIGHT_TRANSIENT = "preflight_transient"
    KILL_SWITCH = "kill_switch"
    API_REJECTED = "api_rejected"
    OUTCOME_UNKNOWN = "outcome_unknown"
    PROVEN_ABSENT = "proven_absent"
    RETRY_EXHAUSTED = "retry_exhausted"


_S = DraftStatus
_R = Reason

ALLOWED: dict[tuple[DraftStatus, DraftStatus], frozenset[Reason]] = {
    (_S.AWAITING_APPROVAL, _S.APPROVED): frozenset({_R.OWNER_APPROVED}),
    (_S.AWAITING_APPROVAL, _S.REJECTED): frozenset({_R.OWNER_REJECTED}),
    (_S.AWAITING_APPROVAL, _S.EXPIRED): frozenset({_R.DRAFT_TTL}),
    (_S.AWAITING_APPROVAL, _S.CANCELLED): frozenset(
        {_R.PROJECT_CLOSED, _R.BID_EXISTS, _R.CARD_REFUSED, _R.REPLY_NOT_SUPPORTED}
    ),
    (_S.APPROVED, _S.SUBMITTING): frozenset({_R.CLAIMED}),
    (_S.APPROVED, _S.CANCELLED): frozenset({_R.PROJECT_CLOSED, _R.APPROVAL_EXPIRED}),
    (_S.SUBMITTING, _S.SUBMITTED): frozenset({_R.BID_PLACED, _R.OWN_BID_FOUND}),
    (_S.SUBMITTING, _S.CANCELLED): frozenset(
        {_R.PROJECT_CLOSED, _R.PRICE_POLICY, _R.APPROVAL_MISMATCH}
    ),
    (_S.SUBMITTING, _S.APPROVED): frozenset(
        {_R.NO_BIDS_LEFT, _R.CAPS_REACHED, _R.PREFLIGHT_TRANSIENT, _R.KILL_SWITCH}
    ),
    (_S.SUBMITTING, _S.FAILED): frozenset({_R.API_REJECTED}),
    (_S.SUBMITTING, _S.SUBMIT_UNKNOWN): frozenset({_R.OUTCOME_UNKNOWN}),
    (_S.SUBMIT_UNKNOWN, _S.SUBMITTED): frozenset({_R.OWN_BID_FOUND}),
    (_S.SUBMIT_UNKNOWN, _S.APPROVED): frozenset({_R.PROVEN_ABSENT}),
    # No POST runs in submit_unknown, so an API rejection cannot happen here: the
    # draft fails when its single retry is spent or the outcome stays unprovable.
    (_S.SUBMIT_UNKNOWN, _S.FAILED): frozenset({_R.RETRY_EXHAUSTED, _R.OUTCOME_UNKNOWN}),
}

TERMINAL: frozenset[DraftStatus] = frozenset(
    {_S.SUBMITTED, _S.FAILED, _S.REJECTED, _S.EXPIRED, _S.CANCELLED}
)
# Statuses in which a draft may still turn into a bid, so it counts against the
# bid allowance (selection.BidBudget.drafts_pending).
PENDING: frozenset[DraftStatus] = frozenset(
    {_S.AWAITING_APPROVAL, _S.APPROVED, _S.SUBMITTING, _S.SUBMIT_UNKNOWN}
)
# Recovering an unknown outcome by retrying is allowed once per draft.
MAX_UNKNOWN_RECOVERIES = 1


class InvalidTransitionError(ValueError):
    """The requested status change is not in the status machine."""


@dataclass(frozen=True, slots=True)
class TransitionContext:
    """Facts about the draft that some edges depend on. Always supplied in full.

    ``unknown_recoveries`` counts earlier ``submit_unknown -> approved`` moves (stored
    on the draft). ``approval_valid`` is the result of ``approval_matches`` for the
    draft's approval, or False when it has none.
    """

    unknown_recoveries: int
    approval_valid: bool

    def __post_init__(self) -> None:
        if type(self.unknown_recoveries) is not int or self.unknown_recoveries < 0:
            raise ValueError("unknown_recoveries must be a non negative integer")


def check_transition(
    current: DraftStatus, target: DraftStatus, reason: Reason, context: TransitionContext
) -> None:
    """Raise unless ``current -> target`` is allowed for ``reason`` in ``context``."""
    reasons = ALLOWED.get((current, target))
    if reasons is None:
        raise InvalidTransitionError(f"{current} -> {target} is not allowed")
    if reason not in reasons:
        raise InvalidTransitionError(f"{current} -> {target} is not allowed for {reason}")
    if target is _S.APPROVED and not context.approval_valid:
        raise InvalidTransitionError(f"{current} -> approved needs a valid approval")
    if (current, target) == (_S.SUBMIT_UNKNOWN, _S.APPROVED) and (
        context.unknown_recoveries >= MAX_UNKNOWN_RECOVERIES
    ):
        raise InvalidTransitionError("an unknown outcome may be retried only once")


def is_terminal(status: DraftStatus) -> bool:
    return status in TERMINAL


def approval_matches(
    *, current_rev: int, approved_rev: int, approved_hash: str, revision_hash: str
) -> bool:
    """Whether an approval still covers the draft as it stands (spec section 5).

    The approval must be for the current revision and its hash must equal the hash
    recomputed from that stored revision.
    """
    return current_rev == approved_rev and approved_hash == revision_hash
