"""Claiming, fencing and settling one submit as the runner, on a real database."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from freelancer_agent.domain.transitions import DraftStatus, InvalidTransitionError, Reason
from freelancer_agent.store.repository import CLAIM_STALLED_AFTER
from freelancer_agent.store.submits import (
    SEND_WITHIN,
    Claim,
    ClaimRefusal,
    OtherSubmits,
    SubmitRepository,
)
from tests.e2e.test_store_recovery import moves, state
from tests.fixtures.drafts import HASH, insert_open_draft
from tests.fixtures.hourly_world import World, server, world
from tests.fixtures.postgres import as_role, reset_role

__all__ = ["server", "world"]

Conn = psycopg.Connection[Any]
TTL = timedelta(hours=12)
MARGIN = timedelta(seconds=30)
S = DraftStatus
R = Reason


@pytest.fixture
def submits(db: Conn) -> SubmitRepository:
    return SubmitRepository(db)


def approved(db: Conn, *, honest: bool = True, **ages: timedelta) -> str:
    draft_id = insert_open_draft(db, 1, "approved", honest=honest, **ages)
    as_role(db, "fa_drafter")
    return draft_id


def claimed(db: Conn, submits: SubmitRepository) -> Claim:
    claim = submits.claim(approved(db), TTL)
    assert isinstance(claim, Claim)
    return claim


def age_claim(db: Conn, claim: Claim, by: timedelta) -> Claim:
    """The same claim, made ``by`` earlier."""
    reset_role(db)
    db.execute("SET LOCAL session_replication_role = replica")
    row = db.execute(
        "UPDATE drafts SET claimed_at = claimed_at - %s WHERE id = %s RETURNING claimed_at",
        (by, claim.draft_id),
    ).fetchone()
    db.execute("SET LOCAL session_replication_role = origin")
    as_role(db, "fa_drafter")
    assert row is not None
    return replace(claim, claimed_at=row[0])


def test_a_claim_holds_what_was_approved(db: Conn, submits: SubmitRepository) -> None:
    draft_id = approved(db)
    claim = submits.claim(draft_id, TTL)
    assert isinstance(claim, Claim)
    assert (claim.draft_id, claim.project_id, claim.bid.rev) == (draft_id, 1, 1)
    assert (claim.bid.amount_minor, claim.bid.currency, claim.bid.period_days) == (12000, "USD", 3)
    assert (claim.bid.floor_minor, claim.bid.ceiling_minor) == (3000, 37500)
    assert claim.bid.text == "A proposal."
    assert claim.approved_hash == claim.bid.content_hash()
    assert (claim.exchange_rate, claim.hours_low_clamped) == (Decimal(1), None)
    assert claim.project_type == "fixed"
    assert "A proposal." not in repr(claim)
    assert db.execute("SELECT approved_at FROM approvals").fetchone() == (claim.approved_at,)
    row = db.execute("SELECT status, submit_attempts, claimed_at FROM drafts").fetchone()
    assert row == ("submitting", 1, claim.claimed_at)
    (noted,) = moves(db, draft_id)
    assert (noted["from"], noted["to"], noted["reason"]) == ("approved", "submitting", "claimed")


def test_the_approved_revision_is_loaded_never_a_later_one(
    db: Conn, submits: SubmitRepository
) -> None:
    draft_id = approved(db)
    reset_role(db)
    # The guards refuse this; here they are off.
    db.execute("SET LOCAL session_replication_role = replica")
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " VALUES (%s, 2, 99, 'USD', 1, 'Another text.', %s, 'mcp', 1, 100, 1)",
        (draft_id, HASH),
    )
    db.execute("UPDATE drafts SET current_rev = 2")
    db.execute("SET LOCAL session_replication_role = origin")
    as_role(db, "fa_drafter")
    claim = submits.claim(draft_id, TTL)
    assert isinstance(claim, Claim)
    assert (claim.bid.rev, claim.bid.amount_minor, claim.bid.text) == (1, 12000, "A proposal.")


@pytest.mark.parametrize("status", ["awaiting_approval", "submitting", "submit_unknown"])
def test_only_an_approved_bid_is_claimed(db: Conn, submits: SubmitRepository, status: Any) -> None:
    draft_id = insert_open_draft(db, 1, status)
    before = state(db, draft_id)
    as_role(db, "fa_drafter")
    assert submits.claim(draft_id, TTL) is ClaimRefusal.NOT_APPROVED
    assert submits.claim(str(uuid.uuid4()), TTL) is ClaimRefusal.NOT_APPROVED
    assert state(db, draft_id) == before


def test_a_pause_refuses_the_claim_and_changes_nothing(db: Conn, submits: SubmitRepository) -> None:
    draft_id = approved(db)
    reset_role(db)
    db.execute("UPDATE runtime_state SET paused = true")
    as_role(db, "fa_drafter")
    assert submits.claim(draft_id, TTL) is ClaimRefusal.PAUSED
    assert (state(db, draft_id)[0], moves(db, draft_id)) == ("approved", [])


@pytest.mark.parametrize(("ago", "good"), [(TTL - MARGIN, True), (TTL + MARGIN, False)])
def test_an_approval_holds_only_for_its_time(
    db: Conn, submits: SubmitRepository, ago: timedelta, good: bool
) -> None:
    draft_id = approved(db, approved_ago=ago)
    done = submits.claim(draft_id, TTL)
    if good:
        assert isinstance(done, Claim)
    else:
        assert done is ClaimRefusal.LAPSED
        assert (state(db, draft_id)[0], moves(db, draft_id)) == ("approved", [])


@pytest.mark.parametrize("gap", [-MARGIN, MARGIN])
def test_a_released_draft_is_claimed_again_only_when_the_last_claim_is_dead(
    db: Conn, submits: SubmitRepository, gap: timedelta
) -> None:
    claim = claimed(db, submits)
    assert submits.settle(claim, S.APPROVED, R.PREFLIGHT_TRANSIENT)
    age_claim(db, claim, CLAIM_STALLED_AFTER + gap)
    again = submits.claim(claim.draft_id, TTL)
    if gap < timedelta(0):
        assert again is ClaimRefusal.TOO_FRESH
        assert state(db, claim.draft_id)[0] == "approved"
        assert len(moves(db, claim.draft_id)) == 2
        assert db.execute("SELECT submit_attempts FROM drafts").fetchone() == (1,)
    else:
        assert isinstance(again, Claim)
        assert db.execute("SELECT submit_attempts FROM drafts").fetchone() == (2,)
        # The first job wakes up: it may neither send nor judge the new claim.
        assert not submits.may_send(claim)
        assert not submits.settle(claim, S.FAILED, R.API_REJECTED)
        assert submits.may_send(again)


@pytest.mark.parametrize(("gap", "early"), [(-MARGIN, True), (MARGIN, False)])
def test_the_fence_closes_three_minutes_after_the_claim(
    db: Conn, submits: SubmitRepository, gap: timedelta, early: bool
) -> None:
    claim = age_claim(db, claimed(db, submits), SEND_WITHIN + gap)
    assert submits.may_send(claim) is early
    # What was sent in time may still be recorded after that.
    assert submits.settle(claim, S.SUBMITTED, R.BID_PLACED, remote_id=77)


@pytest.mark.parametrize(
    ("target", "reason", "remote_id", "disposition"),
    [
        (S.SUBMITTED, R.BID_PLACED, 77, "bid_submitted"),
        (S.SUBMITTED, R.OWN_BID_FOUND, 77, "bid_submitted"),
        (S.CANCELLED, R.PROJECT_CLOSED, None, "closed"),
        (S.CANCELLED, R.PRICE_POLICY, None, "drafted"),
        (S.CANCELLED, R.APPROVAL_MISMATCH, None, "drafted"),
        (S.FAILED, R.API_REJECTED, None, "drafted"),
        (S.SUBMIT_UNKNOWN, R.OUTCOME_UNKNOWN, None, "drafted"),
    ],
)
def test_an_outcome_is_recorded_once(  # noqa: PLR0913, PLR0917
    db: Conn,
    submits: SubmitRepository,
    target: DraftStatus,
    reason: Reason,
    remote_id: int | None,
    disposition: str,
) -> None:
    claim = claimed(db, submits)
    assert submits.settle(claim, target, reason, remote_id=remote_id)
    assert state(db, claim.draft_id) == (target.value, 0, remote_id, disposition, 0)
    assert not submits.may_send(claim)
    assert not submits.settle(claim, S.FAILED, R.API_REJECTED)
    noted = moves(db, claim.draft_id)[-1]
    assert (noted["to"], noted["reason"]) == (target.value, reason.value)
    assert noted.get("remote_id") == remote_id
    assert len(moves(db, claim.draft_id)) == 2


@pytest.mark.parametrize(
    ("target", "reason"),
    [(S.CANCELLED, R.KILL_SWITCH), (S.EXPIRED, R.DRAFT_TTL), (S.FAILED, R.RETRY_EXHAUSTED)],
)
def test_an_outcome_outside_the_status_machine_is_refused(
    db: Conn, submits: SubmitRepository, target: DraftStatus, reason: Reason
) -> None:
    claim = claimed(db, submits)
    with pytest.raises(InvalidTransitionError):
        submits.settle(claim, target, reason)
    assert state(db, claim.draft_id)[0] == "submitting"


def test_a_bid_that_is_not_what_was_approved_is_never_released(
    db: Conn, submits: SubmitRepository
) -> None:
    claim = submits.claim(approved(db, honest=False), TTL)
    assert isinstance(claim, Claim)
    assert claim.approved_hash == HASH != claim.bid.content_hash()
    with pytest.raises(InvalidTransitionError):
        submits.settle(claim, S.APPROVED, R.KILL_SWITCH)
    assert submits.settle(claim, S.CANCELLED, R.APPROVAL_MISMATCH)


def test_a_bid_id_belongs_to_a_placed_bid_only(db: Conn, submits: SubmitRepository) -> None:
    claim = claimed(db, submits)
    with pytest.raises(ValueError, match="remote id"):
        submits.settle(claim, S.SUBMITTED, R.BID_PLACED)
    with pytest.raises(ValueError, match="remote id"):
        submits.settle(claim, S.FAILED, R.API_REJECTED, remote_id=7)


def test_the_other_submits_are_counted(db: Conn, submits: SubmitRepository) -> None:
    claim = claimed(db, submits)
    day = timedelta(days=1)
    insert_open_draft(db, 2, "submitting", claimed_ago=timedelta(0))
    insert_open_draft(db, 3, "submit_unknown", claimed_ago=day)
    insert_open_draft(db, 4, "approved")
    insert_open_draft(db, 5, "awaiting_approval")
    for project_id, ago in ((6, timedelta(0)), (7, day)):
        sent = insert_open_draft(db, project_id, "submitting", claimed_ago=ago)
        db.execute(
            "UPDATE drafts SET status = 'submitted', submitted_remote_id = %s WHERE id = %s",
            (project_id * 10, sent),
        )
    as_role(db, "fa_drafter")
    late = datetime.now(UTC) - day / 2
    early = late - day

    def count(day_start: datetime, placed_since: datetime) -> OtherSubmits:
        return submits.other_submits(claim, day_start=day_start, placed_since=placed_since)

    assert count(late, early) == OtherSubmits(2, 2, frozenset({60, 70}))
    assert count(early, late) == OtherSubmits(4, 2, frozenset({60}))
    assert count(late, datetime.now(UTC) + day).placed == frozenset()
    for unzoned in ((late.replace(tzinfo=None), late), (late, late.replace(tzinfo=None))):
        with pytest.raises(ValueError, match="timezone aware"):
            count(*unzoned)


def test_two_jobs_at_once_make_one_claim(world: World) -> None:
    with world.admin.transaction():
        draft_id = insert_open_draft(world.admin, 1, "approved")

    def start(_: int) -> Claim | ClaimRefusal:
        with psycopg.connect(world.runner_url.get_secret_value(), autocommit=True) as db:
            return SubmitRepository(db).claim(draft_id, TTL)

    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(start, range(4)))
    assert sum(isinstance(one, Claim) for one in done) == 1
    assert done.count(ClaimRefusal.NOT_APPROVED) == 3
    assert world.rows("SELECT submit_attempts FROM drafts") == [(1,)]
