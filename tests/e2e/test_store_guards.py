"""E2E: the 0002 guards (status machine, approvals, revisions, roles, audit)."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from freelancer_agent.domain.transitions import ALLOWED
from tests.fixtures.postgres import as_role, insert_project, reset_role

Conn = psycopg.Connection[Any]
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
        "author": "llm",
    }
    values.update(overrides)
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days,"
        " text, content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " VALUES (%s, %s, %s, %s, %s, 'A proposal.', %s, %s, %s, %s, %s)",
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


def refused(db: Conn, query: LiteralString | sql.Composed, params: tuple[Any, ...] = ()) -> bool:
    try:
        with db.transaction():
            db.execute(query, params)
    except (errors.CheckViolation, errors.InsufficientPrivilege, errors.ForeignKeyViolation):
        return True
    return False


class TestStatusMachine:
    def test_the_database_allows_exactly_the_python_edges(self, db: Conn, ids: Ids) -> None:
        allowed_in_db: set[tuple[str, str]] = set()
        for src, dst in itertools.product(PATHS, PATHS):
            if src == dst:
                continue
            draft = draft_in(db, ids, src)
            bump = (src, dst) == ("submit_unknown", "approved")
            try:
                with db.transaction():
                    set_status(db, draft, dst, bump_recoveries=bump)
            except errors.CheckViolation:
                continue
            allowed_in_db.add((src, dst))
        python = {(a.value, b.value) for a, b in ALLOWED}
        assert allowed_in_db == python

    def test_new_drafts_must_start_clean(self, db: Conn, ids: Ids) -> None:
        project = ids.project(db)
        columns: tuple[tuple[LiteralString, LiteralString], ...] = (  # fixed fragments, not input
            ("status", "'approved'"),
            ("current_rev", "2"),
            ("unknown_recoveries", "1"),
            ("submit_attempts", "3"),
            ("claimed_at", "now()"),
        )
        for column, value in columns:
            query = sql.SQL(
                "INSERT INTO drafts (kind, project_id, source, expires_at, {})"
                " VALUES ('bid', %s, 'runner', now(), {})"
            ).format(sql.Identifier(column), sql.SQL(value))
            assert refused(
                db,
                query,
                (project,),
            ), column

    def test_approved_needs_an_approval_of_the_current_content(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        assert refused(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))
        approve(db, draft)
        add_revision(db, draft, 2, content_hash=HASH_2)  # an edit after the approval
        db.execute("UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
        assert refused(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))

    def test_an_unknown_outcome_is_retried_at_most_once(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "submit_unknown")
        assert refused(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (draft,))
        set_status(db, draft, "approved", bump_recoveries=True)
        set_status(db, draft, "submitting")
        set_status(db, draft, "submit_unknown")
        assert refused(
            db,
            "UPDATE drafts SET status = 'approved', unknown_recoveries = 2 WHERE id = %s",
            (draft,),
        )
        set_status(db, draft, "failed")

    def test_recoveries_change_only_with_the_retry(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "submitting")
        assert refused(db, "UPDATE drafts SET unknown_recoveries = 1 WHERE id = %s", (draft,))

    def test_current_rev_advances_by_one_while_waiting(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        assert refused(db, "UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
        add_revision(db, draft, 2)
        add_revision(db, draft, 3)
        assert refused(db, "UPDATE drafts SET current_rev = 3 WHERE id = %s", (draft,))
        db.execute("UPDATE drafts SET current_rev = 2 WHERE id = %s", (draft,))
        approve(db, draft, rev=2)
        set_status(db, draft, "approved")
        assert refused(db, "UPDATE drafts SET current_rev = 3 WHERE id = %s", (draft,))


class TestRevisions:
    def test_revisions_cannot_be_changed(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        assert refused(db, "UPDATE draft_revisions SET text = 'x' WHERE draft_id = %s", (draft,))

    def test_only_maintenance_deletes_revisions(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        query: LiteralString = "DELETE FROM draft_revisions WHERE draft_id = %s"
        assert refused(db, query, (draft,))
        for role in ("fa_drafter", "fa_approver", "fa_mcp"):
            as_role(db, role)
            assert refused(db, query, (draft,)), role
            reset_role(db)
        as_role(db, "fa_maintenance")
        db.execute(query, (draft,))

    def test_revisions_are_numbered_without_gaps(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, draft, 2)
        add_revision(db, draft, 1)
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, draft, 3)

    @pytest.mark.parametrize(
        "changes",
        [{"floor_minor": 3100}, {"ceiling_minor": 37000}, {"exchange_rate": 2}],
    )
    def test_later_revisions_keep_the_price_snapshot(
        self, db: Conn, ids: Ids, changes: dict[str, Any]
    ) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, draft, 2, **changes)
        add_revision(db, draft, 2, amount_minor=15000)  # a new price inside the snapshot

    def test_bids_need_a_snapshot_and_replies_have_no_price(self, db: Conn, ids: Ids) -> None:
        bid = new_draft(db, ids.project(db))
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, bid, floor_minor=None, ceiling_minor=None)
        row = db.execute(
            "INSERT INTO drafts (kind, thread_id, source, expires_at)"
            " VALUES ('reply', 5, 'runner', now()) RETURNING id::text"
        ).fetchone()
        assert row is not None
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, row[0], floor_minor=None, ceiling_minor=None, exchange_rate=None)

    def test_no_revision_once_the_draft_left_waiting(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "approved")
        with pytest.raises(errors.CheckViolation), db.transaction():
            add_revision(db, draft, 2)


class TestApprovals:
    def test_only_a_waiting_drafts_current_revision_is_approved(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        add_revision(db, draft, 2, content_hash=HASH_2)
        with pytest.raises(errors.CheckViolation), db.transaction():
            approve(db, draft, rev=2, content_hash=HASH_2)  # rev 2 is not current yet
        rejected = new_draft(db, ids.project(db))
        add_revision(db, rejected)
        set_status(db, rejected, "rejected")
        with pytest.raises(errors.CheckViolation), db.transaction():
            approve(db, rejected)

    def test_approvals_are_immutable(self, db: Conn, ids: Ids) -> None:
        draft = draft_in(db, ids, "awaiting_approval")
        assert refused(db, "UPDATE approvals SET github_run_id = 2 WHERE draft_id = %s", (draft,))
        assert refused(db, "DELETE FROM approvals WHERE draft_id = %s", (draft,))

    def test_a_used_token_stays_used(self, db: Conn, ids: Ids) -> None:
        draft = new_draft(db, ids.project(db))
        add_revision(db, draft)
        db.execute(
            "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action,"
            " expires_at, used_at) VALUES (%s, %s, 1, %s, 'approve', now(), now())",
            ("e" * 64, draft, HASH),
        )
        as_role(db, "fa_approver")
        assert refused(
            db, "UPDATE approval_tokens SET used_at = NULL WHERE token_hash = %s", ("e" * 64,)
        )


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
            with pytest.raises(errors.InsufficientPrivilege), db.transaction():
                add_revision(db, draft, rev)

    def test_the_laptop_only_cancels_its_own_waiting_drafts(self, db: Conn, ids: Ids) -> None:
        own = new_draft(db, ids.project(db), source="mcp")
        runner = new_draft(db, ids.project(db))
        add_revision(db, own)
        approve(db, own)
        as_role(db, "fa_mcp")
        assert refused(db, "UPDATE drafts SET status = 'approved' WHERE id = %s", (own,))
        assert refused(db, "UPDATE drafts SET status = 'cancelled' WHERE id = %s", (runner,))
        db.execute("UPDATE drafts SET status = 'cancelled' WHERE id = %s", (own,))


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
