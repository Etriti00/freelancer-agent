from __future__ import annotations

import itertools

import pytest

from freelancer_agent.domain.transitions import (
    ALLOWED,
    PENDING,
    TERMINAL,
    DraftStatus,
    InvalidTransitionError,
    Reason,
    TransitionContext,
    approval_matches,
    check_transition,
    is_terminal,
)

S = DraftStatus
R = Reason
OK = TransitionContext(unknown_recoveries=0, approval_valid=True)
ALL_EDGES = [(src, dst, reason) for (src, dst), reasons in ALLOWED.items() for reason in reasons]


@pytest.mark.parametrize(("current", "target", "reason"), ALL_EDGES)
def test_every_listed_edge_is_allowed(current: S, target: S, reason: R) -> None:
    check_transition(current, target, reason, OK)


@pytest.mark.parametrize(
    ("current", "target"),
    [pair for pair in itertools.product(S, S) if pair not in ALLOWED],
)
def test_every_unlisted_edge_is_refused(current: S, target: S) -> None:
    for reason in R:
        with pytest.raises(InvalidTransitionError, match="not allowed"):
            check_transition(current, target, reason, OK)


@pytest.mark.parametrize(("current", "target", "reason"), ALL_EDGES)
def test_a_listed_edge_refuses_any_other_reason(current: S, target: S, reason: R) -> None:
    for other in set(R) - ALLOWED[(current, target)]:
        with pytest.raises(InvalidTransitionError, match=f"for {other}"):
            check_transition(current, target, other, OK)


def test_terminal_statuses_have_no_way_out() -> None:
    for status in TERMINAL:
        assert is_terminal(status)
        assert not any(src == status for src, _ in ALLOWED)


def test_non_terminal_statuses_can_always_move() -> None:
    for status in set(S) - TERMINAL:
        assert not is_terminal(status)
        assert any(src == status for src, _ in ALLOWED)


def test_pending_and_terminal_partition_every_status() -> None:
    assert set(S) == PENDING | TERMINAL
    assert not PENDING & TERMINAL


def test_kill_switch_only_ever_releases_a_claim() -> None:
    """Pausing never cancels or expires a draft (spec section 5)."""
    edges = {(src, dst) for src, dst, reason in ALL_EDGES if reason is R.KILL_SWITCH}
    assert edges == {(S.SUBMITTING, S.APPROVED)}


def test_reaching_a_cap_releases_the_claim_instead_of_leaving_it_stuck() -> None:
    check_transition(S.SUBMITTING, S.APPROVED, R.CAPS_REACHED, OK)


def test_a_hash_mismatch_at_submit_cancels_without_a_post() -> None:
    check_transition(S.SUBMITTING, S.CANCELLED, R.APPROVAL_MISMATCH, OK)
    assert R.APPROVAL_MISMATCH not in ALLOWED[(S.SUBMITTING, S.FAILED)]


def test_a_refused_card_cancels_only_a_waiting_draft() -> None:
    check_transition(S.AWAITING_APPROVAL, S.CANCELLED, R.CARD_REFUSED, OK)
    for current in (S.APPROVED, S.SUBMITTING):
        with pytest.raises(InvalidTransitionError, match="card_refused"):
            check_transition(current, S.CANCELLED, R.CARD_REFUSED, OK)


def test_nothing_reaches_submitted_without_a_bid_outcome() -> None:
    reasons = {reason for _, dst, reason in ALL_EDGES if dst is S.SUBMITTED}
    assert reasons == {R.BID_PLACED, R.OWN_BID_FOUND}


def test_no_api_rejection_is_possible_after_an_unknown_outcome() -> None:
    assert R.API_REJECTED not in ALLOWED[(S.SUBMIT_UNKNOWN, S.FAILED)]
    check_transition(S.SUBMIT_UNKNOWN, S.FAILED, R.RETRY_EXHAUSTED, OK)


@pytest.mark.parametrize(
    ("current", "reason"),
    [(src, reason) for src, dst, reason in ALL_EDGES if dst is S.APPROVED],
)
def test_every_move_into_approved_needs_a_valid_approval(current: S, reason: R) -> None:
    stale = TransitionContext(unknown_recoveries=0, approval_valid=False)
    with pytest.raises(InvalidTransitionError, match="valid approval"):
        check_transition(current, S.APPROVED, reason, stale)


def test_approval_validity_does_not_affect_other_edges() -> None:
    no_approval = TransitionContext(unknown_recoveries=0, approval_valid=False)
    check_transition(S.AWAITING_APPROVAL, S.REJECTED, R.OWNER_REJECTED, no_approval)
    check_transition(S.SUBMITTING, S.SUBMITTED, R.BID_PLACED, no_approval)


def test_unknown_outcome_may_be_retried_once() -> None:
    check_transition(S.SUBMIT_UNKNOWN, S.APPROVED, R.PROVEN_ABSENT, OK)
    spent = TransitionContext(unknown_recoveries=1, approval_valid=True)
    with pytest.raises(InvalidTransitionError, match="only once"):
        check_transition(S.SUBMIT_UNKNOWN, S.APPROVED, R.PROVEN_ABSENT, spent)


def test_spent_retries_do_not_affect_other_edges() -> None:
    spent = TransitionContext(unknown_recoveries=5, approval_valid=True)
    check_transition(S.SUBMIT_UNKNOWN, S.SUBMITTED, R.OWN_BID_FOUND, spent)
    check_transition(S.SUBMIT_UNKNOWN, S.FAILED, R.RETRY_EXHAUSTED, spent)
    check_transition(S.SUBMITTING, S.APPROVED, R.KILL_SWITCH, spent)


@pytest.mark.parametrize("bad", [-1, True])
def test_context_rejects_invalid_recovery_counts(bad: int) -> None:
    with pytest.raises(ValueError, match="non negative integer"):
        TransitionContext(unknown_recoveries=bad, approval_valid=True)


class TestApprovalMatches:
    def test_current_revision_with_equal_hash_matches(self) -> None:
        assert approval_matches(current_rev=2, approved_rev=2, approved_hash="h", revision_hash="h")

    @pytest.mark.parametrize(
        ("current_rev", "approved_rev", "revision_hash"),
        [(3, 2, "h"), (2, 2, "other")],
    )
    def test_stale_revision_or_changed_content_does_not_match(
        self, current_rev: int, approved_rev: int, revision_hash: str
    ) -> None:
        assert not approval_matches(
            current_rev=current_rev,
            approved_rev=approved_rev,
            approved_hash="h",
            revision_hash=revision_hash,
        )
