"""Listing unfinished drafts and moving them along the status machine, on a real database."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import psycopg
import pytest

from freelancer_agent.domain.transitions import DraftStatus, InvalidTransitionError, Reason
from freelancer_agent.store.repository import (
    CLAIM_STALLED_AFTER,
    SUBMIT_OVERDUE_AFTER,
    OpenDraft,
    Repository,
)
from tests.fixtures.drafts import HASH, insert_open_draft
from tests.fixtures.postgres import as_role, insert_draft, reset_role

Conn = psycopg.Connection[Any]
TTL = timedelta(hours=12)
MARGIN = timedelta(seconds=30)
S = DraftStatus
R = Reason


def only(repo: Repository, db: Conn) -> OpenDraft:
    as_role(db, "fa_drafter")
    (draft,) = repo.open_bid_drafts(TTL)
    return draft


def state(db: Conn, draft_id: str) -> tuple[Any, ...]:
    """Draft status, recoveries and bid id, the project's disposition, unused tokens."""
    row = db.execute(
        "SELECT d.status, d.unknown_recoveries, d.submitted_remote_id, p.disposition,"
        " (SELECT count(*) FROM approval_tokens t WHERE t.draft_id = d.id AND used_at IS NULL)"
        " FROM drafts d JOIN projects p ON p.id = d.project_id WHERE d.id = %s",
        (draft_id,),
    ).fetchone()
    assert row is not None
    return row


def moves(db: Conn, draft_id: str) -> list[Any]:
    reset_role(db)
    rows = db.execute(
        "SELECT details FROM audit_log WHERE event = 'draft_moved' AND draft_id = %s ORDER BY id",
        (draft_id,),
    ).fetchall()
    return [row[0] for row in rows]


class TestOpenDrafts:
    def test_only_unfinished_bid_drafts_are_listed_oldest_first(
        self, repo: Repository, db: Conn
    ) -> None:
        statuses = ("submit_unknown", "awaiting_approval", "submitting", "approved")
        ids = [insert_open_draft(db, pid, status) for pid, status in enumerate(statuses, 1)]
        for pid, finished in enumerate(("rejected", "expired", "cancelled"), 10):
            insert_open_draft(db, pid, "awaiting_approval")
            db.execute("UPDATE drafts SET status = %s WHERE project_id = %s", (finished, pid))
        db.execute(
            "INSERT INTO drafts (kind, thread_id, source, expires_at)"
            " VALUES ('reply', 5, 'runner', now() + interval '1 hour')"
        )
        as_role(db, "fa_drafter")
        listed = repo.open_bid_drafts(TTL)
        assert [(d.draft_id, d.project_id, d.status.value) for d in listed] == [
            (draft_id, pid, status)
            for pid, (draft_id, status) in enumerate(zip(ids, statuses, strict=True), 1)
        ]

    @pytest.mark.parametrize(("age", "lapsed"), [(-MARGIN, False), (MARGIN, True)])
    def test_an_approval_lapses_after_its_lifetime(
        self, repo: Repository, db: Conn, age: timedelta, lapsed: bool
    ) -> None:
        insert_open_draft(db, 1, "approved", approved_ago=TTL + age)
        assert only(repo, db).lapsed is lapsed

    @pytest.mark.parametrize(("left", "lapsed"), [(MARGIN, False), (-MARGIN, True)])
    def test_a_waiting_draft_lapses_at_its_expiry(
        self, repo: Repository, db: Conn, left: timedelta, lapsed: bool
    ) -> None:
        draft_id = insert_open_draft(db, 1, "awaiting_approval")
        db.execute(
            "UPDATE drafts SET expires_at = clock_timestamp() + %s WHERE id = %s", (left, draft_id)
        )
        assert only(repo, db).lapsed is lapsed

    @pytest.mark.parametrize("status", ["submitting", "submit_unknown"])
    @pytest.mark.parametrize(
        ("claimed_ago", "stalled"),
        [(CLAIM_STALLED_AFTER - MARGIN, False), (CLAIM_STALLED_AFTER + MARGIN, True), (None, True)],
    )
    def test_a_claim_stalls_once_its_submit_can_no_longer_arrive(
        self,
        repo: Repository,
        db: Conn,
        status: Any,
        claimed_ago: timedelta | None,
        stalled: bool,
    ) -> None:
        insert_open_draft(db, 1, status, claimed_ago=claimed_ago)
        assert only(repo, db).stalled is stalled

    @pytest.mark.parametrize(("age", "lapsed"), [(-MARGIN, False), (MARGIN, True)])
    def test_an_unknown_outcome_lapses_a_lifetime_after_its_claim(
        self, repo: Repository, db: Conn, age: timedelta, lapsed: bool
    ) -> None:
        insert_open_draft(db, 1, "submit_unknown", approved_ago=TTL * 2, claimed_ago=TTL + age)
        assert only(repo, db).lapsed is lapsed

    @pytest.mark.parametrize(("age", "lapsed"), [(-MARGIN, False), (MARGIN, True)])
    def test_an_unknown_outcome_without_a_claim_time_lapses_after_its_approval(
        self, repo: Repository, db: Conn, age: timedelta, lapsed: bool
    ) -> None:
        insert_open_draft(db, 1, "submit_unknown", approved_ago=TTL + age)
        assert only(repo, db).lapsed is lapsed

    def test_a_submit_under_way_neither_lapses_nor_is_overdue(
        self, repo: Repository, db: Conn
    ) -> None:
        insert_open_draft(db, 1, "submitting", approved_ago=TTL * 2, claimed_ago=TTL * 2)
        draft = only(repo, db)
        assert (draft.lapsed, draft.overdue) == (False, False)

    @pytest.mark.parametrize("ttl", [timedelta(0), -TTL])
    def test_a_lifetime_that_would_end_every_draft_is_refused(
        self, repo: Repository, ttl: timedelta
    ) -> None:
        with pytest.raises(ValueError, match="positive"):
            repo.open_bid_drafts(ttl)

    @pytest.mark.parametrize(("age", "overdue"), [(-MARGIN, False), (MARGIN, True)])
    def test_an_approval_is_overdue_once_its_own_submit_run_was_lost(
        self, repo: Repository, db: Conn, age: timedelta, overdue: bool
    ) -> None:
        insert_open_draft(db, 1, "approved", approved_ago=SUBMIT_OVERDUE_AFTER + age)
        assert only(repo, db).overdue is overdue

    def test_an_old_claim_of_a_released_draft_is_not_stalled(
        self, repo: Repository, db: Conn
    ) -> None:
        insert_open_draft(db, 1, "approved", claimed_ago=timedelta(hours=1))
        assert only(repo, db).stalled is False


class TestMoveDraft:
    @pytest.mark.parametrize(
        ("status", "target", "reason", "remote_id", "expected"),
        [
            ("awaiting_approval", S.EXPIRED, R.DRAFT_TTL, None, (0, None, "expired")),
            ("awaiting_approval", S.CANCELLED, R.PROJECT_CLOSED, None, (0, None, "closed")),
            ("approved", S.CANCELLED, R.APPROVAL_EXPIRED, None, (0, None, "expired")),
            ("approved", S.CANCELLED, R.PROJECT_CLOSED, None, (0, None, "closed")),
            ("submitting", S.SUBMIT_UNKNOWN, R.OUTCOME_UNKNOWN, None, (0, None, "drafted")),
            ("submit_unknown", S.SUBMITTED, R.OWN_BID_FOUND, 77, (0, 77, "bid_submitted")),
            ("submit_unknown", S.APPROVED, R.PROVEN_ABSENT, None, (1, None, "drafted")),
            ("submit_unknown", S.FAILED, R.OUTCOME_UNKNOWN, None, (0, None, "drafted")),
        ],
    )
    def test_a_move_settles_the_draft_its_tokens_and_its_project_together(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        status: Any,
        target: DraftStatus,
        reason: Reason,
        remote_id: int | None,
        expected: tuple[Any, ...],
    ) -> None:
        draft_id = insert_open_draft(db, 1, status)
        db.execute(
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at) VALUES (%s, %s, 1, %s, 'approve', now() + interval '1 hour')",
            ("b" * 64, draft_id, HASH),
        )
        assert repo.move_draft(only(repo, db), target, reason, remote_id=remote_id) is True
        assert state(db, draft_id) == (target.value, *expected, 0)
        entry: dict[str, object] = {
            "from": status,
            "to": target.value,
            "reason": reason.value,
            "rev": 1,
        }
        if remote_id is not None:
            entry["remote_id"] = remote_id
        assert moves(db, draft_id) == [entry]

    def test_an_unknown_outcome_is_retried_only_once(self, repo: Repository, db: Conn) -> None:
        draft_id = insert_open_draft(db, 1, "submit_unknown")
        assert repo.move_draft(only(repo, db), S.APPROVED, R.PROVEN_ABSENT)
        reset_role(db)
        for step in ("submitting", "submit_unknown"):
            db.execute("UPDATE drafts SET status = %s WHERE id = %s", (step, draft_id))
        again = only(repo, db)
        with pytest.raises(InvalidTransitionError, match="only once"):
            repo.move_draft(again, S.APPROVED, R.PROVEN_ABSENT)
        assert repo.move_draft(again, S.FAILED, R.RETRY_EXHAUSTED)
        assert state(db, draft_id)[:2] == ("failed", 1)

    @pytest.mark.parametrize(
        ("status", "target", "reason"),
        [
            ("submitting", S.SUBMIT_UNKNOWN, R.OUTCOME_UNKNOWN),
            ("submit_unknown", S.APPROVED, R.PROVEN_ABSENT),
            ("submit_unknown", S.FAILED, R.RETRY_EXHAUSTED),
            ("submit_unknown", S.FAILED, R.OUTCOME_UNKNOWN),
        ],
    )
    @pytest.mark.parametrize(("age", "moved"), [(-MARGIN, False), (MARGIN, True)])
    def test_an_outcome_is_judged_only_once_the_submit_can_no_longer_arrive(  # noqa: PLR0913, PLR0917
        self,
        repo: Repository,
        db: Conn,
        status: Any,
        target: DraftStatus,
        reason: Reason,
        age: timedelta,
        moved: bool,
    ) -> None:
        draft_id = insert_open_draft(db, 1, status, claimed_ago=CLAIM_STALLED_AFTER + age)
        assert repo.move_draft(only(repo, db), target, reason) is moved
        assert state(db, draft_id)[0] == (target.value if moved else status)

    def test_a_bid_that_was_found_settles_a_fresh_claim(self, repo: Repository, db: Conn) -> None:
        draft_id = insert_open_draft(db, 1, "submit_unknown", claimed_ago=timedelta(0))
        draft = only(repo, db)
        assert repo.move_draft(draft, S.SUBMITTED, R.OWN_BID_FOUND, remote_id=7)
        assert state(db, draft_id)[0] == "submitted"
        (entry,) = moves(db, draft_id)
        assert datetime.fromisoformat(entry["claimed_at"]) == draft.claimed_at
        assert entry["remote_id"] == 7

    def test_a_draft_claimed_again_since_it_was_read_is_left_alone(
        self, repo: Repository, db: Conn
    ) -> None:
        draft_id = insert_open_draft(db, 1, "submitting", claimed_ago=timedelta(hours=1))
        stale = only(repo, db)
        assert stale.stalled
        # Released and claimed again: the status is the same, the claim is another one,
        # old enough that only its time tells the two apart.
        db.execute("UPDATE drafts SET status = 'approved' WHERE id = %s", (draft_id,))
        db.execute(
            "UPDATE drafts SET status = 'submitting',"
            " claimed_at = clock_timestamp() - interval '20 minutes' WHERE id = %s",
            (draft_id,),
        )
        assert repo.move_draft(stale, S.SUBMIT_UNKNOWN, R.OUTCOME_UNKNOWN) is False
        assert state(db, draft_id)[0] == "submitting"
        assert moves(db, draft_id) == []

    def test_a_draft_the_owner_decided_meanwhile_is_left_alone(
        self, repo: Repository, db: Conn
    ) -> None:
        draft_id = insert_open_draft(db, 1, "awaiting_approval")
        stale = only(repo, db)
        db.execute("UPDATE drafts SET status = 'rejected' WHERE id = %s", (draft_id,))
        assert repo.move_draft(stale, S.EXPIRED, R.DRAFT_TTL) is False
        assert state(db, draft_id)[::3] == ("rejected", "drafted")

    def test_a_lapsed_laptop_draft_leaves_the_project_to_the_runner(
        self, repo: Repository, db: Conn
    ) -> None:
        reset_role(db)
        db.execute(
            "INSERT INTO projects (id, type, budget_min_minor, currency, exchange_rate,"
            " bid_count, submitted_at, status) VALUES (9, 'fixed', 1, 'USD', 1, 0, now(), 'active')"
        )
        draft_id = insert_draft(db, 9, source="mcp")
        assert repo.move_draft(only(repo, db), S.EXPIRED, R.DRAFT_TTL)
        assert state(db, draft_id)[::3] == ("expired", "new")

    def test_a_lapsed_laptop_draft_does_not_end_a_project_the_runner_drafted(
        self, repo: Repository, db: Conn
    ) -> None:
        first = insert_open_draft(db, 1, "awaiting_approval")
        db.execute("UPDATE drafts SET status = 'cancelled' WHERE id = %s", (first,))
        draft_id = insert_draft(db, 1, source="mcp")
        assert repo.move_draft(only(repo, db), S.EXPIRED, R.DRAFT_TTL)
        assert state(db, draft_id)[::3] == ("expired", "drafted")

    @pytest.mark.parametrize(
        ("status", "target", "reason"),
        [
            ("awaiting_approval", S.CANCELLED, R.APPROVAL_EXPIRED),
            ("approved", S.FAILED, R.OUTCOME_UNKNOWN),
            ("submitting", S.CANCELLED, R.APPROVAL_EXPIRED),
        ],
    )
    def test_a_move_outside_the_status_machine_changes_nothing(
        self, repo: Repository, db: Conn, status: Any, target: DraftStatus, reason: Reason
    ) -> None:
        draft_id = insert_open_draft(db, 1, status)
        with pytest.raises(InvalidTransitionError):
            repo.move_draft(only(repo, db), target, reason)
        assert state(db, draft_id)[0] == status

    @pytest.mark.parametrize(
        ("status", "target", "reason"),
        [
            ("approved", S.SUBMITTING, R.CLAIMED),
            ("awaiting_approval", S.CANCELLED, R.CARD_REFUSED),
            ("approved", S.CANCELLED, R.BID_EXISTS),
        ],
    )
    def test_moves_that_need_more_than_a_status_are_refused(
        self, repo: Repository, db: Conn, status: Any, target: DraftStatus, reason: Reason
    ) -> None:
        draft_id = insert_open_draft(db, 1, status)
        with pytest.raises(ValueError, match="not a move reconcile makes"):
            repo.move_draft(only(repo, db), target, reason)
        assert state(db, draft_id)[0] == status

    def test_a_bid_id_belongs_to_a_submitted_draft_only(self, repo: Repository, db: Conn) -> None:
        insert_open_draft(db, 1, "submit_unknown")
        draft = only(repo, db)
        with pytest.raises(ValueError, match="remote id"):
            repo.move_draft(draft, S.SUBMITTED, R.OWN_BID_FOUND)
        with pytest.raises(ValueError, match="remote id"):
            repo.move_draft(draft, S.APPROVED, R.PROVEN_ABSENT, remote_id=7)
