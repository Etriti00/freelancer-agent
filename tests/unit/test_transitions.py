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
    approval_matches,
    check_transition,
    is_terminal,
)

S = DraftStatus
R = Reason
ALL_EDGES = [(src, dst, reason) for (src, dst), reasons in ALLOWED.items() for reason in reasons]


@pytest.mark.parametrize(("current", "target", "reason"), ALL_EDGES)
def test_every_listed_edge_is_allowed(current: S, target: S, reason: R) -> None:
    check_transition(current, target, reason)


@pytest.mark.parametrize(
    ("current", "target"),
    [pair for pair in itertools.product(S, S) if pair not in ALLOWED],
)
def test_every_unlisted_edge_is_refused(current: S, target: S) -> None:
    for reason in R:
        with pytest.raises(InvalidTransitionError, match="not allowed"):
            check_transition(current, target, reason)


@pytest.mark.parametrize(("current", "target", "reason"), ALL_EDGES)
def test_a_listed_edge_refuses_any_other_reason(current: S, target: S, reason: R) -> None:
    for other in set(R) - ALLOWED[(current, target)]:
        with pytest.raises(InvalidTransitionError, match=f"for {other}"):
            check_transition(current, target, other)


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


def test_nothing_reaches_submitted_without_a_bid_outcome() -> None:
    reasons = {reason for _, dst, reason in ALL_EDGES if dst is S.SUBMITTED}
    assert reasons == {R.BID_PLACED, R.OWN_BID_FOUND}


def test_approval_is_only_reached_from_awaiting_or_a_released_claim() -> None:
    sources = {src for src, dst in ALLOWED if dst is S.APPROVED}
    assert sources == {S.AWAITING_APPROVAL, S.SUBMITTING, S.SUBMIT_UNKNOWN}


def test_unknown_outcome_may_be_retried_once() -> None:
    check_transition(S.SUBMIT_UNKNOWN, S.APPROVED, R.PROVEN_ABSENT, unknown_recoveries=0)
    with pytest.raises(InvalidTransitionError, match="only once"):
        check_transition(S.SUBMIT_UNKNOWN, S.APPROVED, R.PROVEN_ABSENT, unknown_recoveries=1)


def test_unknown_outcome_can_still_resolve_after_the_retry_is_spent() -> None:
    check_transition(S.SUBMIT_UNKNOWN, S.SUBMITTED, R.OWN_BID_FOUND, unknown_recoveries=1)
    check_transition(S.SUBMIT_UNKNOWN, S.FAILED, R.OUTCOME_UNKNOWN, unknown_recoveries=1)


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
