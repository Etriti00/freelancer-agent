"""E2E: the 0002 guards (status machine, approvals, revisions, roles, audit).

Every refusal is asserted by its CONSTRAINT name, so a test cannot pass because
some other rule (a grant, a CHECK, a foreign key) happened to refuse first.
"""

from __future__ import annotations

import itertools
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from freelancer_agent.domain.transitions import ALLOWED
from freelancer_agent.store.migrate import upgrade
from tests.fixtures.postgres import (
    DatabaseUrls,
    as_role,
    insert_project,
    reset_role,
    start_neon_like,
)

Conn = psycopg.Connection[Any]
Query = LiteralString | sql.SQL | sql.Composed
HASH = "a" * 64
HASH_2 = "b" * 64

# How to reach each status from a waiting draft that already has an approval,
# using only allowed moves.
PATHS: dict[str, list[str]] = {
    "awaiting_approval": [],
    "approved": ["approved"],
    "submitting": ["approved", "submitting"],
    "submitted": ["approved", "submitting", "submitted"],
    "submit_unknown": ["approved", "submitting", "submit_unknown"],
    "failed": ["approved", "submitting", "failed"],
    "rejected": ["rejected"],
    "expired": ["expired"],
    "cancelled": ["cancelled"],
}


class Ids:
    def __init__(self) -> None:
        self.next_project = 1000

    def project(self, db: Conn) -> int:
        self.next_project += 1
        return insert_project(db, self.next_project)


@pytest.fixture
def ids() -> Ids:
    return Ids()


def new_draft(db: Conn, project: int, *, source: str = "runner") -> str:
    row = db.execute(
        "INSERT INTO drafts (kind, project_id, source, expires_at)"
        " VALUES ('bid', %s, %s, now() + interval '12 hours') RETURNING id::text",
        (project, source),
    ).fetchone()
    assert row is not None
    return row[0]


def add_revision(db: Conn, draft: str, rev: int = 1, **overrides: Any) -> None:
    values: dict[str, Any] = {
        "amount_minor": 12000,
        "currency": "USD",
        "period_days": 3,
        "content_hash": HASH,
        "floor_minor": 3000,
        "ceiling_minor": 37500,
        "exchange_rate": 1,
        "hours_low_clamped": None,
        "author": "llm",
    }
    values.update(overrides)
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate,"
        " hours_low_clamped)"
        " VALUES (%s, %s, %s, %s, %s, 'A proposal.', %s, %s, %s, %s, %s, %s)",
        (
            draft,
            rev,
            values["amount_minor"],
            values["currency"],
            values["period_days"],
            values["content_hash"],
            values["author"],
            values["floor_minor"],
            values["ceiling_minor"],
            values["exchange_rate"],
            values["hours_low_clamped"],
        ),
    )


def approve(db: Conn, draft: str, rev: int = 1, content_hash: str = HASH) -> None:
    db.execute(
        "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
        " telegram_update_id, github_run_id) VALUES (%s, %s, %s, 1, 1, 1)",
        (draft, rev, content_hash),
    )


def set_status(db: Conn, draft: str, status: str, *, bump_recoveries: bool = False) -> None:
    if bump_recoveries:
        db.execute(
            "UPDATE drafts SET status = %s, unknown_recoveries = unknown_recoveries + 1"
            " WHERE id = %s",
            (status, draft),
        )
    else:
        db.execute("UPDATE drafts SET status = %s WHERE id = %s", (status, draft))


def draft_in(db: Conn, ids: Ids, status: str) -> str:
    """A bid draft with an approved revision 1, moved to ``status`` by allowed steps."""
    draft = new_draft(db, ids.project(db))
    add_revision(db, draft)
    approve(db, draft)
    for step in PATHS[status]:
        set_status(db, draft, step)
    return draft


def refusal(db: Conn, query: Query, params: tuple[Any, ...] = ()) -> str | None:
    """The CONSTRAINT name of the error ``query`` raises, or None when it succeeds."""
    try:
        with db.transaction():
            db.execute(query, params)
    except psycopg.Error as exc:
        return exc.diag.constraint_name or type(exc).__name__
    return None


def laptop_cancels(db: Conn, draft: str) -> bool:
    row = db.execute("SELECT laptop_cancel_draft(%s)", (draft,)).fetchone()
    assert row is not None
    return row[0]


class TestStatusMachine:
    def test_the_database_allows_exactly_the_python_edges(self, db: Conn, ids: Ids) -> None:
        """All 72 moves between different statuses, compared with ALLOWED."""
        allowed_in_db: set[tuple[str, str]] = set()
        for src, dst in itertools.permutations(PATHS, 2):
            draft = draft_in(db, ids, src)
            bump = (src, dst) == ("submit_unknown", "approved")
            column: LiteralString = ", unknown_recoveries = unknown_recoveries + 1" if bump else ""
            outcome = refusal(
                db,
                sql.SQL("UPDATE drafts SET status = %s{} WHERE id = %s").format(sql.SQL(column)),
                (dst, draft),
            )
            if outcome is None:
                allowed_in_db.add((src, dst))
            else:
                assert outcome == "draft_status_edge", (src, dst, outcome)
        assert allowed_in_db == {(a.value, b.value) for a, b in ALLOWED}

    def test_new_drafts_must_start_clean(self, db: Conn, ids: Ids) -> None:
        project = ids.project(db)
        columns: tuple[tuple[LiteralString, LiteralString], ...] = (  # fixed fragments
            ("status", "'approved'"),
            ("current_rev", "2"),
            ("unknown_recoveries", "1"),
            ("submit_attempts", "3"),
            ("claimed_at", "now()"),
            ("submitted_remote_id", "7"),
        )
        for column, value in columns:
            query = sql.SQL(
                "INSERT INTO drafts (kind, project_id, source, expires_at, {})"
                " VALUES ('bid', %s, 'runner', now(), {})"
            ).format(sql.Identifier(column), sql.SQL(value))
            assert refusal(db, query, (project,)) == "draft_insert_clean", column

    def test_approved_needs_an_approval_of_the_current_content(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        add_revision(db, draft, 2, content_hash=HASH_2)
        assert (
            refusal(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))
            == "draft_approval_required"
        )

    def test_an_approval_is_final(self, db: Conn, ids: Ids) -> None:
        """Advancing current_rev after an approval would strand the draft forever."""
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        add_revision(db, draft, 2, content_hash=HASH_2)  # an edit drafted before approval
        approve(db, draft)
        assert (
            refusal(db, "UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
            == "draft_current_rev_after_approval"
        )

    def test_an_expired_draft_cannot_be_approved(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        approve(db, draft)
        db.execute(
            "UPDATE drafts SET expires_at = now() - interval '1 minute' WHERE id = %s", (draft,)
        )
        assert (
            refusal(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))
            == "draft_approval_expired"
        )

    def test_expiry_uses_the_wall_clock_not_the_transaction_start(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        approve(db, draft)
        db.execute(
            "UPDATE drafts SET expires_at = clock_timestamp() + interval '200 milliseconds'"
            " WHERE id = %s",
            (draft,),
        )
        db.execute("SELECT pg_sleep(0.3)")  # same transaction: now() has not moved
        assert (
            refusal(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))
            == "draft_approval_expired"
        )

    def test_an_unknown_outcome_is_retried_once_and_counted(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "submit_unknown")
        approve_without_count: LiteralString = "UPDATE drafts SET status = 'approved' WHERE id = %s"
        assert refusal(db, approve_without_count, (draft,)) == "draft_retry_once"
        set_status(db, draft, "approved", bump_recoveries=True)
        set_status(db, draft, "submitting")
        set_status(db, draft, "submit_unknown")
        # The counter is already 1: neither leaving it nor bumping it again works.
        assert refusal(db, approve_without_count, (draft,)) == "draft_retry_once"
        set_status(db, draft, "failed")

    def test_recoveries_change_only_with_the_retry(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "submitting")
        assert (
            refusal(db, "UPDATE drafts SET unknown_recoveries = 1 WHERE id = %s", (draft,))
            == "draft_recoveries_rule"
        )

    def test_current_rev_advances_by_one_while_waiting(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        advance: LiteralString = "UPDATE drafts SET current_rev = %s WHERE id = %s"
        assert refusal(db, advance, (2, draft)) == "draft_current_rev_exists"
        add_revision(db, draft, 2)
        add_revision(db, draft, 3)
        assert refusal(db, advance, (3, draft)) == "draft_current_rev_rule"
        db.execute(advance, (2, draft))
        set_status(db, draft, "rejected")
        assert refusal(db, advance, (3, draft)) == "draft_current_rev_rule"


class TestRevisions:
    def test_revisions_cannot_be_changed(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        assert (
            refusal(db, "UPDATE draft_revisions SET text = 'x' WHERE draft_id = %s", (draft,))
            == "revision_immutable"
        )

    def test_only_maintenance_deletes_revisions_and_approvals(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        approve(db, draft)
        assert (
            refusal(db, "DELETE FROM draft_revisions WHERE draft_id = %s", (draft,))
            == "revision_delete_maintenance"
        )
        assert (
            refusal(db, "DELETE FROM approvals WHERE draft_id = %s", (draft,))
            == "approval_delete_maintenance"
        )
        set_status(db, draft, "approved")
        as_role(db, "fa_maintenance")
        # An approved but unsent draft keeps the approval it will be sent on.
        assert (
            refusal(db, "DELETE FROM approvals WHERE draft_id = %s", (draft,))
            == "approval_delete_terminal"
        )
        assert (
            refusal(db, "DELETE FROM draft_revisions WHERE draft_id = %s", (draft,))
            == "revision_delete_terminal"
        )
        reset_role(db)
        set_status(db, draft, "cancelled")
        as_role(db, "fa_maintenance")
        db.execute("DELETE FROM approvals WHERE draft_id = %s", (draft,))
        db.execute("DELETE FROM draft_revisions WHERE draft_id = %s", (draft,))

    def test_a_revision_needs_an_existing_draft(self, db: Conn) -> None:
        with pytest.raises(errors.ForeignKeyViolation) as caught, db.transaction():
            add_revision(db, "00000000-0000-7000-8000-000000000000")
        assert caught.value.diag.constraint_name == "revision_missing_draft"

    def test_no_revision_once_an_approval_exists(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        approve(db, draft)
        with pytest.raises(errors.CheckViolation) as caught, db.transaction():
            add_revision(db, draft, 2, content_hash=HASH_2)
        assert caught.value.diag.constraint_name == "revision_after_approval"

    def test_revisions_are_numbered_without_gaps(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        with pytest.raises(errors.CheckViolation) as gap, db.transaction():
            add_revision(db, draft, 2)
        assert gap.value.diag.constraint_name == "revision_numbering"
        add_revision(db, draft, 1)

    @pytest.mark.parametrize(
        "changes",
        [
            {"floor_minor": 3100},
            {"ceiling_minor": 37000},
            {"exchange_rate": 2},
            {"hours_low_clamped": 5},
            {"currency": "EUR"},
        ],
    )
    def test_later_revisions_keep_the_price_snapshot(
        self, db: Conn, ids: Ids, changes: dict[str, Any]
    ) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        with pytest.raises(errors.CheckViolation) as caught, db.transaction():
            add_revision(db, draft, 2, **changes)
        assert caught.value.diag.constraint_name == "revision_snapshot"
        add_revision(db, draft, 2, amount_minor=15000)  # a new price inside the snapshot

    def test_bids_need_a_snapshot_and_replies_have_no_price(self, db: Conn, ids: Ids) -> None:
        bid = new_draft(db, ids.project(db))
        with pytest.raises(errors.CheckViolation) as bid_error, db.transaction():
            add_revision(db, bid, amount_minor=None, currency=None, period_days=None)
        assert bid_error.value.diag.constraint_name == "revision_bid_price"
        row = db.execute(
            "INSERT INTO drafts (kind, thread_id, source, expires_at)"
            " VALUES ('reply', 5, 'runner', now()) RETURNING id::text"
        ).fetchone()
        assert row is not None
        with pytest.raises(errors.CheckViolation) as reply_error, db.transaction():
            add_revision(db, row[0], floor_minor=None, ceiling_minor=None, exchange_rate=None)
        assert reply_error.value.diag.constraint_name == "revision_reply_price"

    def test_no_revision_once_the_draft_left_waiting(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "approved")
        with pytest.raises(errors.CheckViolation) as caught, db.transaction():
            add_revision(db, draft, 2)
        assert caught.value.diag.constraint_name == "revision_draft_not_waiting"


class TestApprovals:
    def test_only_a_waiting_drafts_current_revision_is_approved(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        add_revision(db, draft, 2, content_hash=HASH_2)
        with pytest.raises(errors.CheckViolation) as not_current, db.transaction():
            approve(db, draft, rev=2, content_hash=HASH_2)
        assert not_current.value.diag.constraint_name == "approval_current_waiting"
        rejected = new_draft(db, ids.project(db))
        add_revision(db, rejected)
        set_status(db, rejected, "rejected")
        with pytest.raises(errors.CheckViolation) as not_waiting, db.transaction():
            approve(db, rejected)
        assert not_waiting.value.diag.constraint_name == "approval_current_waiting"

    def test_approvals_are_immutable(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "awaiting_approval")
        assert (
            refusal(db, "UPDATE approvals SET github_run_id = 2 WHERE draft_id = %s", (draft,))
            == "approval_immutable"
        )

    def test_a_token_is_used_once(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        token = "e" * 64
        db.execute(
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at) VALUES (%s, %s, 1, %s, 'approve', now() + interval '1 hour')",
            (token, draft, HASH),
        )
        as_role(db, "fa_approver")
        db.execute("UPDATE approval_tokens SET used_at = now() WHERE token_hash = %s", (token,))
        for value in ("NULL", "now() + interval '1 second'"):
            query = sql.SQL("UPDATE approval_tokens SET used_at = {} WHERE token_hash = %s").format(
                sql.SQL(value)  # pyright: ignore[reportArgumentType]
            )
            assert refusal(db, query, (token,)) == "token_used_once", value


class TestLaptopRole:
    def test_laptop_drafts_are_attributed_to_it_and_expire_soon(self, db: Conn, ids: Ids) -> None:
        project = ids.project(db)
        as_role(db, "fa_mcp")
        row = db.execute(
            "INSERT INTO drafts (kind, project_id, source, expires_at)"
            " VALUES ('bid', %s, 'runner', '2999-01-01') RETURNING source, expires_at",
            (project,),
        ).fetchone()
        assert row is not None
        assert row[0] == "mcp"
        assert row[1] <= datetime.now(UTC) + timedelta(days=7, minutes=1)

    def test_the_laptop_adds_only_the_first_revision_of_its_own_drafts(
        self, db: Conn, ids: Ids
    ) -> None:
        own = new_draft(db, ids.project(db), source="mcp")
        runner = new_draft(db, ids.project(db))
        as_role(db, "fa_mcp")
        add_revision(db, own, author="owner")
        author = db.execute(
            "SELECT author FROM draft_revisions WHERE draft_id = %s", (own,)
        ).fetchone()
        assert author == ("mcp",)
        for draft, rev in ((runner, 1), (own, 2)):
            with pytest.raises(errors.InsufficientPrivilege) as caught, db.transaction():
                add_revision(db, draft, rev)
            assert caught.value.diag.constraint_name == "revision_laptop_scope"

    @pytest.mark.parametrize(
        ("setup", "target"),
        [
            ("awaiting_approval", "rejected"),  # an allowed edge, but not a cancel
            ("awaiting_approval", "expired"),
            ("approved", "cancelled"),  # a cancel, but no longer waiting
        ],
    )
    def test_the_laptop_only_cancels_its_own_waiting_drafts(
        self, db: Conn, ids: Ids, setup: str, target: str
    ) -> None:
        own = new_draft(db, ids.project(db), source="mcp")
        add_revision(db, own)
        approve(db, own)
        for step in PATHS[setup]:
            set_status(db, own, step)
        as_role(db, "fa_mcp")
        assert (
            refusal(db, "UPDATE drafts SET status = %s WHERE id = %s", (target, own))
            == "InsufficientPrivilege"
        )
        assert laptop_cancels(db, own) is (setup == "awaiting_approval")

    def test_the_laptop_cannot_cancel_runner_drafts_but_can_cancel_its_own(
        self, db: Conn, ids: Ids
    ) -> None:
        own = new_draft(db, ids.project(db), source="mcp")
        runner = new_draft(db, ids.project(db))
        as_role(db, "fa_mcp")
        assert (
            refusal(db, "UPDATE drafts SET status = 'cancelled' WHERE id = %s", (runner,))
            == "InsufficientPrivilege"
        )
        assert laptop_cancels(db, runner) is False
        assert laptop_cancels(db, own) is True
        assert laptop_cancels(db, own) is False
        rows = db.execute("SELECT id::text, status FROM drafts").fetchall()
        assert dict(rows) == {own: "cancelled", runner: "awaiting_approval"}

    def test_the_laptop_cannot_rewrite_a_draft_without_changing_it(
        self, db: Conn, ids: Ids
    ) -> None:
        # A no change update would still rewrite the row, take its lock and break
        # stricter transactions on it, so it is refused like any other change.
        runner = new_draft(db, ids.project(db))
        as_role(db, "fa_mcp")
        assert (
            refusal(db, "UPDATE drafts SET status = status WHERE id = %s", (runner,))
            == "InsufficientPrivilege"
        )


class TestRealRoles:
    """Each role's own work, done as that role, so a grant change that breaks a
    guard's reads fails here rather than in production."""

    def test_runner_drafts_and_approver_approves(self, db: Conn, ids: Ids) -> None:
        project = ids.project(db)
        as_role(db, "fa_drafter")
        draft = new_draft(db, project)
        add_revision(db, draft, author="owner")
        author = db.execute(
            "SELECT author FROM draft_revisions WHERE draft_id = %s", (draft,)
        ).fetchone()
        assert author == ("llm",), "the runner's revisions are always the llm's"
        with pytest.raises(errors.InsufficientPrivilege) as caught, db.transaction():
            add_revision(db, draft, 2)
        assert caught.value.diag.constraint_name == "revision_runner_scope"
        reset_role(db)
        as_role(db, "fa_approver")
        approve(db, draft)
        set_status(db, draft, "approved")

    def test_approver_edits_then_approves_the_new_revision(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        as_role(db, "fa_approver")
        add_revision(db, draft, 2, content_hash=HASH_2, amount_minor=14000, author="owner")
        db.execute("UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
        approve(db, draft, rev=2, content_hash=HASH_2)
        set_status(db, draft, "approved")

    def test_runner_claims_submits_and_recovers(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "approved")
        as_role(db, "fa_drafter")
        db.execute(
            "UPDATE drafts SET status = 'submitting', claimed_at = now(),"
            " submit_attempts = submit_attempts + 1 WHERE id = %s",
            (draft,),
        )
        set_status(db, draft, "submit_unknown")
        reset_role(db)
        db.execute(
            "UPDATE drafts SET claimed_at = claimed_at - interval '10 minutes' WHERE id = %s",
            (draft,),
        )
        as_role(db, "fa_drafter")
        set_status(db, draft, "approved", bump_recoveries=True)  # needs SELECT on approvals
        set_status(db, draft, "submitting")
        set_status(db, draft, "approved")  # kill switch release
        set_status(db, draft, "submitting")
        db.execute(
            "UPDATE drafts SET status = 'submitted', submitted_remote_id = 99 WHERE id = %s",
            (draft,),
        )


class TestAuditActor:
    @pytest.mark.parametrize(
        ("role", "actor"),
        [
            ("fa_mcp", "mcp"),
            ("fa_drafter", "runner"),
            ("fa_approver", "owner"),
            ("fa_maintenance", "system"),
        ],
    )
    def test_the_actor_comes_from_the_database_role(self, db: Conn, role: str, actor: str) -> None:
        as_role(db, role)
        row = db.execute(
            "INSERT INTO audit_log (actor, event) VALUES ('owner', 'claimed') RETURNING actor"
        ).fetchone()
        assert row == (actor,)

    def test_a_login_in_two_groups_cannot_write_the_audit_log(self, db: Conn) -> None:
        # Created inside the rolled back test transaction, so it never persists.
        db.execute("CREATE ROLE fa_test_two_groups IN ROLE fa_mcp, fa_drafter")
        as_role(db, "fa_test_two_groups")
        assert (
            refusal(db, "INSERT INTO audit_log (actor, event) VALUES ('owner', 'x')")
            == "audit_one_group"
        )


# Races need committed work in separate connections, so they use their own server.


@pytest.fixture(scope="module")
def race_database() -> Iterator[DatabaseUrls]:
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url)
        yield database
    finally:
        container.stop()


def wait_until_blocked(admin: Conn, pid: int) -> None:
    """Poll until backend ``pid`` waits on a lock (bounded, no fixed sleep)."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = admin.execute(
            "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()
        if row == ("Lock",):
            return
        time.sleep(0.02)
    raise AssertionError(f"backend {pid} never blocked on a lock")


class Blocked:
    """Runs ``work`` on ``conn`` in a daemon thread and records how it ended."""

    def __init__(self, conn: Conn, work: Callable[[Conn], None]) -> None:
        self.failures: list[BaseException] = []

        def target() -> None:
            try:
                work(conn)
                conn.commit()
            except BaseException as exc:  # collected and asserted by the test
                self.failures.append(exc)
                with suppress(psycopg.Error):
                    conn.rollback()

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    def finish(self) -> None:
        """Join before the connection closes; a hung worker fails loudly."""
        self.thread.join(10)
        assert not self.thread.is_alive(), "the blocked transaction never finished"


def refused_with(blocked: Blocked) -> str | None:
    assert len(blocked.failures) == 1, blocked.failures
    failure = blocked.failures[0]
    assert isinstance(failure, psycopg.Error), failure
    return failure.diag.constraint_name or type(failure).__name__


class TestRaces:
    def setup_draft(self, url: str, project: int) -> str:
        with psycopg.connect(url) as conn:
            insert_project(conn, project)
            draft = new_draft(conn, project)
            add_revision(conn, draft)
            return draft

    def test_a_revision_cannot_land_on_a_draft_that_just_left_waiting(
        self, race_database: DatabaseUrls
    ) -> None:
        url = race_database.superuser_url
        draft = self.setup_draft(url, 70001)
        with (
            psycopg.connect(url) as expirer,
            psycopg.connect(url) as editor,
            psycopg.connect(url, autocommit=True) as admin,
        ):
            set_status(expirer, draft, "expired")  # holds the draft row, uncommitted
            as_role(editor, "fa_approver")
            blocked = Blocked(editor, lambda c: add_revision(c, draft, 2, content_hash=HASH_2))
            try:
                wait_until_blocked(admin, editor.info.backend_pid)
                expirer.commit()
            finally:
                blocked.finish()
        assert refused_with(blocked) == "revision_draft_not_waiting"

    def test_an_approval_cannot_land_on_a_revision_that_just_stopped_being_current(
        self, race_database: DatabaseUrls
    ) -> None:
        url = race_database.superuser_url
        draft = self.setup_draft(url, 70002)
        with (
            psycopg.connect(url) as edit,
            psycopg.connect(url) as approval,
            psycopg.connect(url, autocommit=True) as admin,
        ):
            as_role(edit, "fa_approver")
            add_revision(edit, draft, 2, content_hash=HASH_2)
            edit.execute("UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
            as_role(approval, "fa_approver")
            blocked = Blocked(approval, lambda c: approve(c, draft))
            try:
                wait_until_blocked(admin, approval.info.backend_pid)
                edit.commit()
            finally:
                blocked.finish()
        assert refused_with(blocked) == "approval_current_waiting"

    def test_an_edit_at_repeatable_read_cannot_move_past_a_new_approval(
        self, race_database: DatabaseUrls
    ) -> None:
        """The snapshot cannot see the approval, so the write conflict must stop it."""
        url = race_database.superuser_url
        draft = self.setup_draft(url, 70003)
        with psycopg.connect(url, autocommit=True) as setup:
            add_revision(setup, draft, 2, content_hash=HASH_2)
        with psycopg.connect(url) as edit, psycopg.connect(url) as approval:
            edit.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            as_role(edit, "fa_approver")
            edit.execute("SELECT 1 FROM drafts WHERE id = %s", (draft,))  # take the snapshot
            as_role(approval, "fa_approver")
            approve(approval, draft)
            approval.commit()
            with pytest.raises(errors.SerializationFailure):
                edit.execute("UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
            edit.rollback()
