"""Reconcile end to end: real database, real API and Telegram clients against local stubs.

Covers spec 4.5 step 2: recovering submits that died, retiring drafts that waited
too long or lost their project, and starting lost submit runs (journeys 10 and 22).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr

from freelancer_agent.domain.transitions import DraftStatus, Reason
from freelancer_agent.freelancer.client import FreelancerClient
from freelancer_agent.pipeline.cards import CardResult, CardsService
from freelancer_agent.pipeline.reconcile import (
    CLOCK_MARGIN,
    MAX_FAILED_READS,
    MAX_PROJECT_CHECKS,
    Moved,
    Reconciled,
    Reconciler,
)
from freelancer_agent.store.repository import Repository
from freelancer_agent.telegram.client import TelegramClient
from freelancer_agent.telegram.delivery import MAX_ATTEMPTS
from tests.fixtures.config_factory import make_config
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.freelancer_stub import (
    Reply,
    StubFreelancer,
    bid_json,
    project_json,
    self_json,
)
from tests.fixtures.llm_service import Conn
from tests.fixtures.postgres import as_role, insert_draft, insert_project, reset_role
from tests.fixtures.telegram_stub import BOT_TOKEN, OWNER_CHAT_ID, StubTelegram, api_error

SELF = "users/0.1/self/"
BIDS = "projects/0.1/bids/"
TTL = timedelta(hours=12)  # the configured draft_ttl_hours
LONG_AGO = TTL + timedelta(minutes=1)
STALLED = timedelta(minutes=11)
OVERDUE = timedelta(minutes=6)
S = DraftStatus
R = Reason


class Submits:
    """Stands in for the workflow dispatcher; ``code`` makes every start fail."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.code: str | None = None

    def __call__(self, draft_id: str) -> str | None:
        self.started.append(draft_id)
        return self.code


@pytest.fixture
def submits() -> Submits:
    return Submits()


@pytest.fixture
def reconciler(
    repo: Repository, freelancer_stub: StubFreelancer, telegram_stub: StubTelegram, submits: Submits
) -> Iterator[Reconciler]:
    telegram = TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=telegram_stub.base_url)
    cards = CardsService(repo, telegram, (), sleep=lambda _: None)
    freelancer_stub.success(SELF, self_json())
    freelancer_stub.success(BIDS, {"bids": []})
    with FreelancerClient(
        freelancer_stub.base_url, SecretStr("test-token"), sleep=lambda _: None
    ) as reader:
        yield Reconciler(repo, reader, cards, submits, make_config())


def project_path(project_id: int) -> str:
    return f"projects/0.1/projects/{project_id}/"


def is_open(stub: StubFreelancer, *project_ids: int) -> None:
    for project_id in project_ids:
        stub.success(project_path(project_id), project_json(id=project_id))


def run(reconciler: Reconciler, db: Conn, *, submits_allowed: bool = True) -> Reconciled:
    as_role(db, "fa_drafter")
    return reconciler.run(submits_allowed=submits_allowed)


def status(db: Conn, draft_id: str) -> str:
    row = db.execute("SELECT status FROM drafts WHERE id = %s", (draft_id,)).fetchone()
    assert row is not None
    return row[0]


def bid(project_id: int, *, ago: timedelta = timedelta(0), **changes: Any) -> dict[str, Any]:
    submitted = int((datetime.now(UTC) - ago).timestamp())
    return {**bid_json(project_id), "time_submitted": submitted, **changes}


def give_card(db: Conn, draft_id: str) -> None:
    reset_role(db)
    db.execute("UPDATE drafts SET telegram_message_id = 101 WHERE id = %s", (draft_id,))
    db.execute("UPDATE projects SET title = 'Scraper'")


class TestRecovery:
    def test_a_dead_submit_whose_bid_arrived_is_submitted(
        self,
        reconciler: Reconciler,
        db: Conn,
        freelancer_stub: StubFreelancer,
        telegram_stub: StubTelegram,
        submits: Submits,
    ) -> None:
        draft_id = insert_open_draft(db, 7, "submitting", claimed_ago=STALLED)
        give_card(db, draft_id)
        freelancer_stub.success(BIDS, {"bids": [bid(6), bid(7)]})
        done = run(reconciler, db)
        assert done.moved == [
            Moved(draft_id, 7, S.SUBMIT_UNKNOWN, R.OUTCOME_UNKNOWN),
            Moved(draft_id, 7, S.SUBMITTED, R.OWN_BID_FOUND),
        ]
        row = db.execute("SELECT submitted_remote_id FROM drafts").fetchone()
        assert row == (bid_json(7)["id"],)
        assert telegram_stub.calls[0].body["text"] == "Draft for project #7: Submitted"
        assert (submits.started, done.faults, done.unconfirmed) == ([], [], [])
        # All own bids are read: a project filter that failed would look like absence.
        (query,) = [r.query for r in freelancer_stub.requests if r.path == BIDS]
        assert [name for name, _ in query if name.endswith("[]")] == ["bidders[]"]

    def test_a_dead_submit_whose_bid_never_arrived_is_retried_once_in_its_own_run(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(db, 7, "submitting", approved_ago=STALLED, claimed_ago=STALLED)
        is_open(freelancer_stub, 7)
        freelancer_stub.success(BIDS, {"bids": [bid(6)]})
        done = run(reconciler, db)
        assert [m.reason for m in done.moved] == [R.OUTCOME_UNKNOWN, R.PROVEN_ABSENT]
        assert (submits.started, done.dispatched) == ([draft_id], [draft_id])
        # The retry dies too, and its bid is absent again: no second retry.
        reset_role(db)
        db.execute(
            "UPDATE drafts SET status = 'submitting',"
            " claimed_at = clock_timestamp() - interval '11 minutes'"
        )
        again = run(reconciler, db)
        assert [m.reason for m in again.moved] == [R.OUTCOME_UNKNOWN, R.RETRY_EXHAUSTED]
        assert (status(db, draft_id), submits.started) == ("failed", [draft_id])
        assert (done.unconfirmed, again.unconfirmed) == ([], [7])

    def test_a_retracted_bid_is_never_placed_again(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=STALLED, claimed_ago=STALLED
        )
        freelancer_stub.success(BIDS, {"bids": [bid(7, retracted=True)]})
        run(reconciler, db)
        assert (status(db, draft_id), submits.started) == ("submitted", [])

    def test_a_bid_from_before_the_approval_is_not_taken_for_its_outcome(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=STALLED, claimed_ago=STALLED
        )
        old = bid(7, ago=STALLED + CLOCK_MARGIN + timedelta(minutes=1), retracted=True)
        freelancer_stub.success(BIDS, {"bids": [old]})
        done = run(reconciler, db)
        assert done.moved == [Moved(draft_id, 7, S.FAILED, R.OUTCOME_UNKNOWN)]
        assert (done.unconfirmed, submits.started) == ([7], [])

    def test_a_clock_that_runs_behind_does_not_hide_a_bid(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=STALLED, claimed_ago=STALLED
        )
        behind = STALLED + CLOCK_MARGIN - timedelta(minutes=1)
        freelancer_stub.success(BIDS, {"bids": [bid(7, ago=behind)]})
        run(reconciler, db)
        assert status(db, draft_id) == "submitted"

    def test_the_first_submits_bid_counts_also_after_a_retry(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        first_claim = timedelta(hours=1)
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=first_claim, claimed_ago=STALLED
        )
        freelancer_stub.success(BIDS, {"bids": [bid(7, ago=first_claim)]})
        run(reconciler, db)
        assert status(db, draft_id) == "submitted"

    def test_unreadable_bids_are_no_alarm_for_a_submit_that_may_still_settle(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        insert_open_draft(db, 7, "submit_unknown", claimed_ago=timedelta(minutes=1))
        freelancer_stub.reply(BIDS, Reply(status=403))
        done = run(reconciler, db)
        assert (done.unconfirmed, done.faults) == ([], ["own_bids:403"])

    def test_the_newest_bid_on_the_project_is_the_outcome(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        insert_open_draft(db, 7, "submit_unknown", claimed_ago=STALLED)
        old = bid(7, ago=timedelta(days=9), id=1, retracted=True)
        freelancer_stub.success(BIDS, {"bids": [old, bid(7, id=2), old | {"id": 3}]})
        run(reconciler, db)
        assert db.execute("SELECT submitted_remote_id FROM drafts").fetchone() == (2,)

    def test_a_list_with_other_bidders_proves_nothing(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=STALLED, claimed_ago=STALLED
        )
        freelancer_stub.success(BIDS, {"bids": [bid(7, bidder_id=5)]})
        done = run(reconciler, db)
        assert (done.unconfirmed, done.faults) == ([7], ["own_bids:foreign_bids"])
        assert (status(db, draft_id), submits.started) == ("submit_unknown", [])

    @pytest.mark.parametrize(
        ("bids", "expected"), [([], "submit_unknown"), ([bid(7)], "submitted")]
    )
    def test_a_submit_that_may_still_arrive_is_settled_only_by_its_bid(  # noqa: PLR0913, PLR0917
        self,
        reconciler: Reconciler,
        db: Conn,
        freelancer_stub: StubFreelancer,
        submits: Submits,
        bids: list[Any],
        expected: str,
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=OVERDUE, claimed_ago=timedelta(minutes=1)
        )
        freelancer_stub.success(BIDS, {"bids": bids})
        done = run(reconciler, db)
        assert (status(db, draft_id), submits.started, done.unconfirmed) == (expected, [], [])

    def test_the_kill_switch_does_not_stop_a_recovery_but_its_retry(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=STALLED, claimed_ago=STALLED
        )
        is_open(freelancer_stub, 7)
        done = run(reconciler, db, submits_allowed=False)
        assert (status(db, draft_id), submits.started, done.dispatched) == ("approved", [], [])

    def test_a_retry_without_a_valid_approval_ends_and_the_others_go_on(
        self, reconciler: Reconciler, db: Conn, submits: Submits
    ) -> None:
        broken = insert_open_draft(db, 7, "submit_unknown", claimed_ago=STALLED)
        other = insert_open_draft(db, 8, "submit_unknown", claimed_ago=STALLED)
        # The guards make this impossible, so they have to be off to build it.
        db.execute("SET session_replication_role = replica")
        db.execute("UPDATE approvals SET content_hash = %s WHERE draft_id = %s", ("d" * 64, broken))
        db.execute("SET session_replication_role = origin")
        done = run(reconciler, db, submits_allowed=False)
        assert (status(db, broken), status(db, other)) == ("failed", "approved")
        assert done.unconfirmed == [7]
        assert done.faults[0] == "transition:proven_absent"

    def test_a_live_submit_is_left_alone(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        insert_open_draft(db, 7, "submitting", claimed_ago=timedelta(minutes=9))
        done = run(reconciler, db)
        assert (done, freelancer_stub.requests) == (Reconciled(), [])

    @pytest.mark.parametrize(
        ("claimed_ago", "expected"), [(STALLED, "submit_unknown"), (LONG_AGO, "failed")]
    )
    def test_an_outcome_that_cannot_be_read_is_reported_and_never_retried(  # noqa: PLR0913, PLR0917
        self,
        reconciler: Reconciler,
        db: Conn,
        freelancer_stub: StubFreelancer,
        submits: Submits,
        claimed_ago: timedelta,
        expected: str,
    ) -> None:
        draft_id = insert_open_draft(
            db, 7, "submit_unknown", approved_ago=claimed_ago, claimed_ago=claimed_ago
        )
        freelancer_stub.reply(BIDS, Reply(status=403))
        done = run(reconciler, db)
        assert (done.unconfirmed, done.faults) == ([7], ["own_bids:403"])
        assert (status(db, draft_id), submits.started) == (expected, [])


class TestRetiring:
    @pytest.mark.parametrize(
        ("before", "after", "reason"),
        [
            ("awaiting_approval", S.EXPIRED, R.DRAFT_TTL),
            ("approved", S.CANCELLED, R.APPROVAL_EXPIRED),
        ],
    )
    def test_a_draft_that_waited_too_long_ends_and_its_card_says_so(  # noqa: PLR0913, PLR0917
        self,
        reconciler: Reconciler,
        db: Conn,
        telegram_stub: StubTelegram,
        submits: Submits,
        before: Any,
        after: DraftStatus,
        reason: Reason,
    ) -> None:
        draft_id = insert_open_draft(db, 7, before, approved_ago=LONG_AGO)
        db.execute(
            "UPDATE drafts SET expires_at = now() - interval '1 second' WHERE id = %s", (draft_id,)
        )
        give_card(db, draft_id)
        # Also while the kill switch is on: it stops submits, not ageing.
        done = run(reconciler, db, submits_allowed=False)
        assert done.moved == [Moved(draft_id, 7, after, reason)]
        assert [card.result for card in done.cards] == [CardResult.CLOSED]
        assert telegram_stub.calls[0].body["text"] == "Draft for project #7: Expired"
        assert submits.started == []

    @pytest.mark.parametrize("before", ["awaiting_approval", "approved"])
    def test_a_draft_whose_project_closed_is_cancelled_and_not_submitted(  # noqa: PLR0913, PLR0917
        self,
        reconciler: Reconciler,
        db: Conn,
        freelancer_stub: StubFreelancer,
        telegram_stub: StubTelegram,
        submits: Submits,
        before: Any,
    ) -> None:
        draft_id = insert_open_draft(db, 7, before, approved_ago=OVERDUE)
        give_card(db, draft_id)
        freelancer_stub.success(project_path(7), project_json(id=7, status="closed"))
        done = run(reconciler, db)
        assert done.moved == [Moved(draft_id, 7, S.CANCELLED, R.PROJECT_CLOSED)]
        assert telegram_stub.calls[0].body["text"] == "Draft for project #7: Project closed"
        assert submits.started == []

    def test_a_project_that_cannot_be_read_is_not_taken_as_closed(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        first = insert_open_draft(db, 7, "approved")
        second = insert_open_draft(db, 8, "approved")
        freelancer_stub.reply(project_path(7), Reply(status=404))
        freelancer_stub.success(project_path(8), project_json(id=8, status="closed"))
        done = run(reconciler, db)
        assert done.faults == ["project:404"]
        assert (status(db, first), status(db, second)) == ("approved", "cancelled")

    def test_deleted_projects_do_not_end_the_checks(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        for project_id in range(1, MAX_FAILED_READS + 1):
            insert_open_draft(db, project_id, "awaiting_approval")
            freelancer_stub.reply(project_path(project_id), Reply(status=404))
        last = insert_open_draft(db, 9, "awaiting_approval")
        freelancer_stub.success(project_path(9), project_json(id=9, status="closed"))
        done = run(reconciler, db)
        assert done.faults == ["project:404"] * MAX_FAILED_READS
        assert status(db, last) == "cancelled"

    def test_the_runners_drafts_are_checked_before_the_laptops(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        reset_role(db)
        for project_id in (1, 2):
            insert_draft(db, insert_project(db, project_id), source="mcp")
        insert_open_draft(db, 3, "awaiting_approval")
        is_open(freelancer_stub, 1, 2, 3)
        run(reconciler, db)
        paths = [request.path for request in freelancer_stub.requests]
        assert paths == [project_path(n) for n in (3, 1, 2)]

    def test_a_telegram_outage_is_reported_and_stops_no_draft(
        self, reconciler: Reconciler, db: Conn, telegram_stub: StubTelegram
    ) -> None:
        for project_id in (1, 2):
            draft_id = insert_open_draft(db, project_id, "awaiting_approval")
            db.execute("UPDATE drafts SET expires_at = now() - interval '1 second'")
            give_card(db, draft_id)
        waiting = insert_open_draft(db, 3, "awaiting_approval")
        telegram_stub.queue("editMessageText", *[api_error(500, "x")] * MAX_ATTEMPTS)
        done = run(reconciler, db)
        assert [m.target for m in done.moved] == [S.EXPIRED, S.EXPIRED]
        assert [card.result for card in done.cards] == [CardResult.SEND_FAILED, CardResult.SKIPPED]
        assert len(telegram_stub.calls) == MAX_ATTEMPTS
        assert status(db, waiting) == "awaiting_approval"

    def test_project_checks_stop_once_the_api_is_down(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        # One readable project in between starts the count again.
        for project_id in range(1, 9):
            insert_open_draft(db, project_id, "approved")
            freelancer_stub.reply(project_path(project_id), Reply(status=403))
        is_open(freelancer_stub, 3)
        done = run(reconciler, db)
        assert done.faults == ["project:403"] * (2 + MAX_FAILED_READS)
        assert done.moved == []

    def test_approved_drafts_are_checked_before_a_flood_of_waiting_ones(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        for project_id in range(1, MAX_PROJECT_CHECKS + 2):
            insert_open_draft(db, project_id, "awaiting_approval")
        insert_open_draft(db, 100, "approved")
        is_open(freelancer_stub, *range(1, MAX_PROJECT_CHECKS + 2), 100)
        run(reconciler, db)
        paths = [request.path for request in freelancer_stub.requests]
        assert (paths[0], len(paths)) == (project_path(100), MAX_PROJECT_CHECKS)


class TestDispatching:
    def test_only_an_approved_draft_whose_own_run_was_lost_gets_a_new_one(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        lost = insert_open_draft(db, 1, "approved", approved_ago=OVERDUE)
        insert_open_draft(db, 2, "approved", approved_ago=timedelta(minutes=4))
        insert_open_draft(db, 3, "awaiting_approval")
        is_open(freelancer_stub, 1, 2, 3)
        done = run(reconciler, db)
        assert (submits.started, done.dispatched) == ([lost], [lost])
        # Starting a run changes nothing here: the run itself claims the draft.
        assert status(db, lost) == "approved"

    def test_the_kill_switch_stops_submits_and_cancels_nothing(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        draft_id = insert_open_draft(db, 1, "approved", approved_ago=OVERDUE)
        is_open(freelancer_stub, 1)
        done = run(reconciler, db, submits_allowed=False)
        assert (submits.started, done.moved, status(db, draft_id)) == ([], [], "approved")

    def test_a_failed_start_is_reported_and_left_for_the_next_run(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer, submits: Submits
    ) -> None:
        first = insert_open_draft(db, 1, "approved", approved_ago=OVERDUE)
        insert_open_draft(db, 2, "approved", approved_ago=OVERDUE)
        is_open(freelancer_stub, 1, 2)
        submits.code = "http_401"
        done = run(reconciler, db)
        assert (submits.started, done.dispatched) == ([first], [])
        assert done.faults == ["dispatch:http_401"]


class TestRejected:
    @pytest.mark.parametrize("source", ["runner", "mcp"])
    @pytest.mark.parametrize("before", ["new", "drafted"])
    def test_a_rejected_project_is_settled(
        self, reconciler: Reconciler, db: Conn, source: str, before: str
    ) -> None:
        insert_draft(db, insert_project(db, 1), status="rejected", source=source)
        insert_project(db, 2)
        db.execute("UPDATE projects SET disposition = %s", (before,))
        done = run(reconciler, db, submits_allowed=False)
        assert done.faults == []
        assert dispositions(db) == {1: "rejected", 2: before}

    @pytest.mark.parametrize("ended", ["expired", "cancelled"])
    def test_other_endings_are_no_rejection(
        self, reconciler: Reconciler, db: Conn, ended: Any
    ) -> None:
        insert_draft(db, insert_project(db, 1), status=ended, source="mcp")
        run(reconciler, db)
        assert dispositions(db) == {1: "new"}

    def test_what_is_known_since_stands(
        self, reconciler: Reconciler, db: Conn, freelancer_stub: StubFreelancer
    ) -> None:
        """A newer draft the owner asked for, and a fact learned after the rejection."""
        for project_id in (1, 2):
            insert_draft(db, insert_project(db, project_id), status="rejected")
        insert_draft(db, 1, source="mcp")
        db.execute("UPDATE projects SET disposition = 'closed' WHERE id = 2")
        is_open(freelancer_stub, 1)
        run(reconciler, db)
        assert dispositions(db) == {1: "new", 2: "closed"}

    def test_a_refused_change_is_reported_and_stops_nothing(
        self, reconciler: Reconciler, db: Conn, submits: Submits
    ) -> None:
        reset_role(db)
        db.execute("ALTER TABLE projects ADD CHECK (disposition <> 'rejected')")
        insert_draft(db, insert_project(db, 1), status="rejected")
        overdue = insert_open_draft(db, 2, "approved", approved_ago=OVERDUE)
        assert "store:23514" in run(reconciler, db).faults
        assert submits.started == [overdue]


def insert_reply(db: Conn, source: str) -> None:
    db.execute(
        "WITH draft AS (INSERT INTO drafts (kind, thread_id, project_id, source, expires_at)"
        "   VALUES ('reply', 5, (SELECT min(id) FROM projects), %s, now() + interval '1 year')"
        "   RETURNING id)"
        " INSERT INTO draft_revisions (draft_id, rev, text, content_hash, author)"
        " SELECT id, 1, 'Hello.', repeat('a', 64), 'mcp' FROM draft",
        (source,),
    )


class TestReplies:
    """Nothing here makes a draft of a reply, but the laptop's login can insert one."""

    def test_they_cannot_keep_the_bids_of_the_laptop_out(
        self, reconciler: Reconciler, db: Conn, telegram_stub: StubTelegram
    ) -> None:
        insert_project(db, 1)
        as_role(db, "fa_mcp")
        for _ in range(5):
            insert_reply(db, "mcp")
        assert run(reconciler, db).faults == ["draft:reply"] * 5
        reset_role(db)
        assert db.execute("SELECT DISTINCT status FROM drafts").fetchall() == [("cancelled",)]
        audit = db.execute(
            "SELECT count(DISTINCT draft_id), min(details->>'reason'), min(details->>'to'),"
            " min(project_id), min(details->>'rev')"
            " FROM audit_log WHERE event = 'draft_moved' AND actor = 'runner'"
        ).fetchone()
        assert audit == (5, "reply_not_supported", "cancelled", 1, "1")
        assert telegram_stub.calls == []
        as_role(db, "fa_mcp")
        db.execute(
            "INSERT INTO drafts (kind, project_id, source, expires_at)"
            " VALUES ('bid', 1, 'mcp', now() + interval '3 hours')"
        )

    def test_a_refused_change_is_reported_and_stops_nothing(
        self,
        reconciler: Reconciler,
        db: Conn,
        freelancer_stub: StubFreelancer,
        submits: Submits,
    ) -> None:
        overdue = insert_open_draft(db, 2, "approved", approved_ago=OVERDUE)
        is_open(freelancer_stub, 2)
        insert_reply(db, "runner")
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
        db.execute("ALTER TABLE drafts ADD CHECK (kind <> 'reply' OR status <> 'cancelled')")
        assert run(reconciler, db).faults == ["store:23514"]
        assert submits.started == [overdue]


def dispositions(db: Conn) -> dict[int, str]:
    return dict(db.execute("SELECT id, disposition FROM projects").fetchall())


def test_a_draft_the_database_refuses_to_move_does_not_stop_the_others(
    reconciler: Reconciler, db: Conn
) -> None:
    stuck = insert_open_draft(db, 1, "awaiting_approval")
    other = insert_open_draft(db, 2, "awaiting_approval")
    db.execute("UPDATE drafts SET expires_at = now() - interval '1 second'")
    db.execute("SET CONSTRAINTS ALL IMMEDIATE")  # a table with pending checks cannot change
    db.execute(
        "ALTER TABLE drafts ADD CONSTRAINT stuck CHECK (project_id <> 1 OR status <> 'expired')"
    )
    done = run(reconciler, db)
    assert done.faults == ["store:23514"]
    assert (status(db, stuck), status(db, other)) == ("awaiting_approval", "expired")
