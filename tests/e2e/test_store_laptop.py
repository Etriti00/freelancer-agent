"""What an attacker holding the laptop's database login can still do to the others
(migration 0004), and the claim age rule. Races use committed work in separate
connections, on a server of their own."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from freelancer_agent.store.migrate import downgrade, upgrade
from freelancer_agent.store.repository import CLAIM_STALLED_AFTER, Repository
from tests.e2e.test_store_guards import (
    Blocked,
    add_revision,
    approve,
    laptop_cancels,
    new_draft,
    refusal,
    refused_with,
    set_status,
    wait_until_blocked,
)
from tests.e2e.test_store_repository import project
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.postgres import (
    DatabaseUrls,
    as_role,
    insert_project,
    reset_role,
    start_neon_like,
)

Conn = psycopg.Connection[Any]


def laptop_draft(db: Conn, project: int) -> str:
    draft = new_draft(db, project, source="mcp")
    add_revision(db, draft)
    return draft


class TestLocks:
    @pytest.mark.parametrize("strength", ["UPDATE", "NO KEY UPDATE", "SHARE", "KEY SHARE"])
    @pytest.mark.parametrize("table", ["drafts", "projects", "draft_revisions"])
    def test_the_laptop_cannot_lock_rows(self, db: Conn, table: str, strength: str) -> None:
        laptop_draft(db, insert_project(db))
        as_role(db, "fa_mcp")
        query = sql.SQL("SELECT 1 FROM {} FOR {}").format(
            sql.Identifier(table),
            sql.SQL(strength),  # pyright: ignore[reportArgumentType]
        )
        assert refusal(db, query) == "InsufficientPrivilege"

    @pytest.mark.parametrize("mode", ["SHARE", "EXCLUSIVE", "ACCESS EXCLUSIVE"])
    def test_the_laptop_cannot_lock_the_table_against_writers(self, db: Conn, mode: str) -> None:
        as_role(db, "fa_mcp")
        query: Any = f"LOCK TABLE drafts IN {mode} MODE"
        assert refusal(db, query) == "InsufficientPrivilege"


class TestNeedsRevision:
    @pytest.mark.parametrize("role", ["fa_mcp", "fa_drafter"])
    def test_a_draft_without_a_revision_is_never_committed(self, db: Conn, role: str) -> None:
        project = insert_project(db)
        as_role(db, role)
        new_draft(db, project)
        # What COMMIT does.
        assert refusal(db, "SET CONSTRAINTS ALL IMMEDIATE") == "draft_has_revision"

    @pytest.mark.parametrize("role", ["fa_mcp", "fa_drafter"])
    def test_a_draft_with_its_revision_is_stored(self, db: Conn, role: str) -> None:
        project = insert_project(db)
        as_role(db, role)
        add_revision(db, new_draft(db, project))
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_a_draft_deleted_in_its_own_transaction_is_no_problem(self, db: Conn) -> None:
        draft = new_draft(db, insert_project(db))
        db.execute("DELETE FROM drafts WHERE id = %s", (draft,))
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")


class TestLimits:
    def fill(self, db: Conn, count: int, *, cancel: bool = False) -> None:
        """``count`` laptop drafts, as the laptop makes them."""
        for number in range(count):
            reset_role(db)
            project = insert_project(db, 9000 + number)
            as_role(db, "fa_mcp")
            draft = laptop_draft(db, project)
            if cancel:
                assert laptop_cancels(db, draft)
        reset_role(db)

    def one_more(self, db: Conn, role: str = "fa_mcp") -> str | None:
        reset_role(db)
        project = insert_project(db, 8000)
        as_role(db, role)
        query: LiteralString = (
            "INSERT INTO drafts (kind, project_id, source, expires_at)"
            " VALUES ('bid', %s, 'runner', now())"
        )
        return refusal(db, query, (project,))

    def test_five_laptop_drafts_may_wait(self, db: Conn) -> None:
        self.fill(db, 5)
        assert self.one_more(db) == "draft_laptop_waiting_limit"

    def test_a_cancelled_draft_makes_room(self, db: Conn) -> None:
        self.fill(db, 5)
        draft = db.execute("SELECT id::text FROM drafts LIMIT 1").fetchone()
        assert draft is not None
        as_role(db, "fa_mcp")
        assert laptop_cancels(db, draft[0])
        assert self.one_more(db) is None

    def test_twenty_laptop_drafts_may_be_made_in_a_day(self, db: Conn) -> None:
        self.fill(db, 19, cancel=True)
        reset_role(db)
        project = insert_project(db, 7000)
        as_role(db, "fa_mcp")
        laptop_cancels(db, laptop_draft(db, project))
        assert self.one_more(db) == "draft_laptop_daily_limit"

    def test_yesterdays_drafts_do_not_count(self, db: Conn) -> None:
        self.fill(db, 20, cancel=True)
        db.execute("UPDATE drafts SET created_at = now() - interval '25 hours'")
        assert self.one_more(db) is None

    def test_the_runner_is_not_limited(self, db: Conn) -> None:
        self.fill(db, 5)
        assert self.one_more(db, "fa_drafter") is None


class TestClaims:
    def test_a_claim_is_stamped_by_the_database(self, db: Conn) -> None:
        draft = insert_open_draft(db, 1, "approved")
        as_role(db, "fa_drafter")
        row = db.execute(
            "UPDATE drafts SET status = 'submitting', claimed_at = '2020-01-01' WHERE id = %s"
            " RETURNING clock_timestamp() - claimed_at < interval '5 seconds'",
            (draft,),
        ).fetchone()
        assert row == (True,)

    @pytest.mark.parametrize("value", ["NULL", "'2020-01-01'"])
    def test_a_claim_cannot_be_aged_by_hand(self, db: Conn, value: str) -> None:
        draft = insert_open_draft(db, 1, "submit_unknown", claimed_ago=timedelta(0))
        as_role(db, "fa_drafter")
        for change in ("", ", status = 'failed'"):
            query = sql.SQL("UPDATE drafts SET claimed_at = {}{} WHERE id = %s").format(
                sql.SQL(value),  # pyright: ignore[reportArgumentType]
                sql.SQL(change),
            )
            assert refusal(db, query, (draft,)) == "draft_claim_time"

    @pytest.mark.parametrize(
        ("target", "margin", "outcome"),
        [
            ("approved", timedelta(seconds=-20), "draft_claim_too_fresh"),
            ("failed", timedelta(seconds=-20), "draft_claim_too_fresh"),
            ("submitted", timedelta(seconds=-20), None),
            ("approved", timedelta(0), None),
            ("failed", timedelta(0), None),
        ],
    )
    def test_an_unknown_outcome_is_judged_only_when_the_claim_is_dead(
        self, db: Conn, target: str, margin: timedelta, outcome: str | None
    ) -> None:
        # The margins around the constant keep it equal to the interval in the trigger.
        ago = CLAIM_STALLED_AFTER + margin
        draft = insert_open_draft(db, 1, "submit_unknown", claimed_ago=ago)
        as_role(db, "fa_drafter")
        assert (
            refusal(
                db,
                "UPDATE drafts SET status = %s, unknown_recoveries = unknown_recoveries + %s"
                " WHERE id = %s",
                (target, int(target == "approved"), draft),
            )
            == outcome
        )


@pytest.fixture(scope="module")
def server() -> Iterator[DatabaseUrls]:
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url, "0003")
        yield database
    finally:
        container.stop()


GUARDS: LiteralString = (
    "SELECT string_agg(pg_get_functiondef(oid), '' ORDER BY proname), ("
    "   SELECT string_agg(t.tgname || pg_get_triggerdef(t.oid), '' ORDER BY t.tgname)"
    "   FROM pg_trigger t WHERE NOT t.tgisinternal),"
    " has_column_privilege('fa_mcp', 'drafts', 'status', 'UPDATE')"
    " FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
)


class TestMigration:
    def test_it_refuses_an_unfinished_draft_without_a_revision_then_round_trips(
        self, server: DatabaseUrls
    ) -> None:
        with psycopg.connect(server.superuser_url, autocommit=True) as db:
            before = db.execute(GUARDS).fetchone()
            draft = new_draft(db, insert_project(db, 60001), source="mcp")
            with pytest.raises(Exception, match="an unfinished draft has no revision"):
                upgrade(server.owner_url)
            assert db.execute(GUARDS).fetchone() == before, "a refused upgrade changes nothing"
            set_status(db, draft, "cancelled")
            upgrade(server.owner_url)
            after = db.execute(GUARDS).fetchone()
            assert after is not None
            assert after != before
            assert after[2] is False
            downgrade(server.owner_url, "0003")
            assert db.execute(GUARDS).fetchone() == before
            upgrade(server.owner_url)
            assert db.execute(GUARDS).fetchone() == after


class TestRaces:
    """Runs after the migration test, on the same upgraded server."""

    @pytest.fixture(autouse=True)
    def upgraded(self, server: DatabaseUrls) -> None:
        upgrade(server.owner_url)
        with psycopg.connect(server.superuser_url, autocommit=True) as db:
            db.execute("UPDATE drafts SET status = 'cancelled' WHERE status = 'awaiting_approval'")

    def test_parallel_transactions_cannot_pass_the_limit_together(
        self, server: DatabaseUrls
    ) -> None:
        url = server.superuser_url
        with psycopg.connect(url) as setup:
            for number in range(4):
                laptop_draft(setup, insert_project(setup, 61000 + number))
            insert_project(setup, 61010)
            insert_project(setup, 61011)
        with (
            psycopg.connect(url) as first,
            psycopg.connect(url) as second,
            psycopg.connect(url, autocommit=True) as admin,
        ):
            as_role(first, "fa_mcp")
            as_role(second, "fa_mcp")
            laptop_draft(first, 61010)
            blocked = Blocked(second, lambda c: add_revision(c, new_draft(c, 61011)))
            try:
                wait_until_blocked(admin, second.info.backend_pid)
                first.commit()
            finally:
                blocked.finish()
        assert refused_with(blocked) == "draft_laptop_waiting_limit"

    @pytest.mark.parametrize(
        "level", [psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE]
    )
    def test_an_old_snapshot_cannot_hide_the_drafts_that_wait(
        self, server: DatabaseUrls, level: psycopg.IsolationLevel
    ) -> None:
        with psycopg.connect(server.superuser_url) as db:
            db.isolation_level = level
            as_role(db, "fa_mcp")
            assert (
                refusal(
                    db,
                    "INSERT INTO drafts (kind, thread_id, source, expires_at)"
                    " VALUES ('reply', 5, 'mcp', now())",
                )
                == "draft_laptop_isolation"
            )

    def test_an_open_laptop_draft_does_not_stop_discovery(self, server: DatabaseUrls) -> None:
        url = server.superuser_url
        with psycopg.connect(url) as setup:
            Repository(setup).upsert_project(project(id=63000))
        with psycopg.connect(url) as laptop, psycopg.connect(url) as runner:
            as_role(laptop, "fa_mcp")
            laptop_draft(laptop, 63000)  # its foreign key locks the project
            as_role(runner, "fa_drafter")
            runner.execute("SET LOCAL lock_timeout = '2s'")
            Repository(runner).upsert_project(project(id=63000))

    def test_an_open_laptop_transaction_does_not_stop_an_approval(
        self, server: DatabaseUrls
    ) -> None:
        url = server.superuser_url
        with psycopg.connect(url) as setup:
            insert_project(setup, 62000)
            runner = new_draft(setup, insert_project(setup, 62001))
            add_revision(setup, runner)
        with psycopg.connect(url) as laptop, psycopg.connect(url) as approver:
            as_role(laptop, "fa_mcp")
            laptop_draft(laptop, 62000)  # everything it may write, never committed
            laptop.execute(
                "INSERT INTO project_analyses (project_id, fit_score, skill_overlap,"
                " prompt_versions, trace_id) VALUES (62001, 1, 0, 'x', 'x')"
            )
            with pytest.raises(errors.InsufficientPrivilege), laptop.transaction():
                add_revision(laptop, runner, 2)
            as_role(approver, "fa_approver")
            approver.execute("SET LOCAL lock_timeout = '2s'")
            approve(approver, runner)
            set_status(approver, runner, "approved")
            approver.commit()
