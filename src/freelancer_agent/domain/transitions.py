"""Draft status machine (spec section 5). Pure.

Every status change goes through ``check_transition``; a database trigger mirrors
the same table so no role can take a different path. Each allowed edge lists the
reasons that justify it, which keeps two invariants checkable in code:

* The kill switch never cancels or expires anything. Its only effect is to release
  a claim (``submitting -> approved``) before a POST.
* A ``submit_unknown`` draft returns to ``approved`` at most once, and only after
  the bid was proven absent; otherwise it resolves to ``submitted`` or ``failed``.
"""

from __future__ import annotations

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
    DRAFT_TTL = "draft_ttl"
    PROJECT_CLOSED = "project_closed"
    BID_EXISTS = "bid_exists"
    APPROVAL_EXPIRED = "approval_expired"
    PRICE_POLICY = "price_policy"
    CLAIMED = "claimed"
    BID_PLACED = "bid_placed"
    OWN_BID_FOUND = "own_bid_found"
    NO_BIDS_LEFT = "no_bids_left"
    PREFLIGHT_TRANSIENT = "preflight_transient"
    KILL_SWITCH = "kill_switch"
    API_REJECTED = "api_rejected"
    OUTCOME_UNKNOWN = "outcome_unknown"
    PROVEN_ABSENT = "proven_absent"


S = DraftStatus
R = Reason

ALLOWED: dict[tuple[DraftStatus, DraftStatus], frozenset[Reason]] = {
    (S.AWAITING_APPROVAL, S.APPROVED): frozenset({R.OWNER_APPROVED}),
    (S.AWAITING_APPROVAL, S.REJECTED): frozenset({R.OWNER_REJECTED}),
    (S.AWAITING_APPROVAL, S.EXPIRED): frozenset({R.DRAFT_TTL}),
    (S.AWAITING_APPROVAL, S.CANCELLED): frozenset({R.PROJECT_CLOSED, R.BID_EXISTS}),
    (S.APPROVED, S.SUBMITTING): frozenset({R.CLAIMED}),
    (S.APPROVED, S.CANCELLED): frozenset({R.PROJECT_CLOSED, R.APPROVAL_EXPIRED}),
    (S.SUBMITTING, S.SUBMITTED): frozenset({R.BID_PLACED, R.OWN_BID_FOUND}),
    (S.SUBMITTING, S.CANCELLED): frozenset({R.PROJECT_CLOSED, R.PRICE_POLICY}),
    (S.SUBMITTING, S.APPROVED): frozenset({R.NO_BIDS_LEFT, R.PREFLIGHT_TRANSIENT, R.KILL_SWITCH}),
    (S.SUBMITTING, S.FAILED): frozenset({R.API_REJECTED}),
    (S.SUBMITTING, S.SUBMIT_UNKNOWN): frozenset({R.OUTCOME_UNKNOWN}),
    (S.SUBMIT_UNKNOWN, S.SUBMITTED): frozenset({R.OWN_BID_FOUND}),
    (S.SUBMIT_UNKNOWN, S.APPROVED): frozenset({R.PROVEN_ABSENT}),
    (S.SUBMIT_UNKNOWN, S.FAILED): frozenset({R.API_REJECTED, R.OUTCOME_UNKNOWN}),
}

TERMINAL: frozenset[DraftStatus] = frozenset(
    {S.SUBMITTED, S.FAILED, S.REJECTED, S.EXPIRED, S.CANCELLED}
)
# Statuses in which a draft may still turn into a bid, so it counts against the
# bid allowance (selection.BidBudget.drafts_pending).
PENDING: frozenset[DraftStatus] = frozenset(
    {S.AWAITING_APPROVAL, S.APPROVED, S.SUBMITTING, S.SUBMIT_UNKNOWN}
)
# Recovering an unknown outcome by retrying is allowed once per draft.
MAX_UNKNOWN_RECOVERIES = 1


class InvalidTransitionError(ValueError):
    """The requested status change is not in the status machine."""


def check_transition(
    current: DraftStatus,
    target: DraftStatus,
    reason: Reason,
    *,
    unknown_recoveries: int = 0,
) -> None:
    """Raise unless ``current -> target`` is allowed for ``reason``.

    ``unknown_recoveries`` counts earlier ``submit_unknown -> approved`` moves of
    this draft; a second one is refused so a draft cannot loop through retries.
    """
    reasons = ALLOWED.get((current, target))
    if reasons is None:
        raise InvalidTransitionError(f"{current} -> {target} is not allowed")
    if reason not in reasons:
        raise InvalidTransitionError(f"{current} -> {target} is not allowed for {reason}")
    if (current, target) == (S.SUBMIT_UNKNOWN, S.APPROVED) and (
        unknown_recoveries >= MAX_UNKNOWN_RECOVERIES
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
