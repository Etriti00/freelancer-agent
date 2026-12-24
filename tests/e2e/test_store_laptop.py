"""What an attacker holding the laptop's database login can still do to the others
(migration 0004), and the claim age rule. Races use committed work in separate
connections, on a server of their own."""

from __future__ import annotations

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from freelancer_agent.llm.types import LlmCallRecord, Role
from freelancer_agent.store.migrate import downgrade, upgrade
from freelancer_agent.store.repository import CLAIM_STALLED_AFTER, Repository
from tests.e2e.test_store_guards import (
    Blocked,
    add_revision,
    approve,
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


class TestModelCosts:
    """Migration 0005: the laptop's model calls count in the budget of the day."""

    START = datetime(2000, 1, 1, tzinfo=UTC)

    @staticmethod
    def call(cost: int) -> LlmCallRecord:
        return LlmCallRecord(
            trace_id="t1",
            role=Role.ANALYST,
            provider="anthropic",
            model="m",
            prompt_version="analyst@1",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
            cost_usd_micros=cost,
            outcome="ok",
            error=None,
            project_id=None,
            draft_id=None,
        )

    def test_both_count_in_one_budget(self, db: Conn) -> None:
        repo = Repository(db)
        for role, cost in (("fa_drafter", 5), ("fa_mcp", 7)):
            as_role(db, role)
            repo.record_llm_call(self.call(cost))
            reset_role(db)
        for role in ("fa_drafter", "fa_mcp"):
            as_role(db, role)
            assert repo.llm_cost_since(self.START) == 12
            reset_role(db)

    @pytest.mark.parametrize(
        "query",
        [
            "SELECT 1 FROM llm_calls FOR KEY SHARE",
            "INSERT INTO llm_calls (id, trace_id, role, provider, model, prompt_version, outcome)"
            " VALUES (uuidv7(), 't', 'r', 'p', 'm', 'v', 'ok')",
            "INSERT INTO llm_calls (created_at, trace_id, role, provider, model, prompt_version,"
            " outcome) VALUES (now() + interval '1 day', 't', 'r', 'p', 'm', 'v', 'ok')",
        ],
    )
    def test_the_laptop_locks_no_row_and_chooses_no_id_or_time(
        self, db: Conn, query: LiteralString
    ) -> None:
        as_role(db, "fa_mcp")
        assert refusal(db, query) == "InsufficientPrivilege"

    def test_forged_costs_use_up_the_budget_but_break_no_run(self, db: Conn) -> None:
        largest = 2**63 - 1
        as_role(db, "fa_mcp")
        for _ in range(2):
            Repository(db).record_llm_call(self.call(largest))
        reset_role(db)
        as_role(db, "fa_drafter")
        assert Repository(db).llm_cost_since(self.START) == largest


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


INSERT: LiteralString = (
    "INSERT INTO drafts (kind, project_id, source, expires_at)"
    " VALUES ('bid', %s, 'runner', clock_timestamp() + %s)"
)


class TestLimits:
    def fill(self, db: Conn, count: int, *, reject: bool = False) -> None:
        """``count`` laptop drafts, as the laptop makes them; the owner may reject each."""
        for number in range(count):
            reset_role(db)
            project = insert_project(db, 9000 + number)
            as_role(db, "fa_mcp")
            draft = laptop_draft(db, project)
            reset_role(db)
            if reject:
                set_status(db, draft, "rejected")

    def one_more(
        self, db: Conn, role: str = "fa_mcp", lasts: timedelta = timedelta(days=1)
    ) -> str | None:
        reset_role(db)
        project = insert_project(db, 8000)
        as_role(db, role)
        return refusal(db, INSERT, (project, lasts))

    def test_five_laptop_drafts_may_wait(self, db: Conn) -> None:
        self.fill(db, 5)
        assert self.one_more(db) == "draft_laptop_waiting_limit"

    def test_a_rejected_draft_makes_room(self, db: Conn) -> None:
        self.fill(db, 4)
        self.fill_one_rejected(db)
        assert self.one_more(db) is None

    def fill_one_rejected(self, db: Conn) -> None:
        project = insert_project(db, 7000)
        as_role(db, "fa_mcp")
        draft = laptop_draft(db, project)
        reset_role(db)
        set_status(db, draft, "rejected")

    def test_twenty_laptop_drafts_may_be_made_in_a_day(self, db: Conn) -> None:
        self.fill(db, 19, reject=True)
        self.fill_one_rejected(db)
        assert self.one_more(db) == "draft_laptop_daily_limit"

    @pytest.mark.parametrize(
        ("age", "outcome"),
        [
            (timedelta(hours=23, minutes=59), "draft_laptop_daily_limit"),
            (timedelta(hours=24, minutes=1), None),
        ],
    )
    def test_drafts_count_for_24_hours(self, db: Conn, age: timedelta, outcome: str | None) -> None:
        self.fill(db, 20, reject=True)
        db.execute("UPDATE drafts SET created_at = clock_timestamp() - %s", (age,))
        assert self.one_more(db) == outcome

    def test_a_draft_from_an_old_transaction_counts_from_its_insert(self, db: Conn) -> None:
        db.execute("SELECT pg_sleep(0.3)")  # now() stays at the start of the transaction
        self.fill(db, 1)
        row = db.execute("SELECT created_at >= now() + interval '0.3 seconds' FROM drafts")
        assert row.fetchone() == (True,)

    def test_a_laptop_draft_lasts_long_enough_for_a_card(self, db: Conn) -> None:
        assert self.one_more(db, lasts=timedelta(minutes=119)) == "draft_laptop_expiry"
        with db.transaction(force_rollback=True):
            reset_role(db)
            project = insert_project(db, 8001)
            as_role(db, "fa_mcp")
            assert refusal(db, INSERT, (project, timedelta(minutes=121))) is None

    def test_the_runner_is_not_limited(self, db: Conn) -> None:
        self.fill(db, 5)
        assert self.one_more(db, "fa_drafter", timedelta(0)) is None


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

    def test_the_approver_cannot_claim(self, db: Conn) -> None:
        draft = insert_open_draft(db, 1, "approved")
        as_role(db, "fa_approver")
        claim: LiteralString = "UPDATE drafts SET status = 'submitting' WHERE id = %s"
        assert refusal(db, claim, (draft,)) == "draft_claim_runner_only"

    @pytest.mark.parametrize("value", ["NULL", "'2020-01-01'"])
    def test_a_claim_cannot_be_aged_by_hand(self, db: Conn, value: str) -> None:
        draft = insert_open_draft(db, 1, "submit_unknown", claimed_ago=2 * CLAIM_STALLED_AFTER)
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

    @pytest.mark.parametrize(
        ("ago", "outcome"),
        [
            (CLAIM_STALLED_AFTER - timedelta(seconds=20), "draft_claim_too_fresh"),
            (CLAIM_STALLED_AFTER, None),
        ],
    )
    def test_a_released_draft_is_claimed_again_only_when_the_claim_is_dead(
        self, db: Conn, ago: timedelta, outcome: str | None
    ) -> None:
        # The first job may still be sending when somebody releases its draft.
        draft = insert_open_draft(db, 1, "submitting", claimed_ago=ago)
        as_role(db, "fa_drafter")
        set_status(db, draft, "approved")
        claim: LiteralString = "UPDATE drafts SET status = 'submitting' WHERE id = %s"
        assert refusal(db, claim, (draft,)) == outcome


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


# Every right on every table and column, and whether it may be passed on.
RIGHTS: LiteralString = (
    "SELECT c.relname, a.attname, x.grantee::regrole::text, x.privilege_type, x.is_grantable"
    " FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid"
    " CROSS JOIN LATERAL aclexplode(a.attacl) x WHERE c.relnamespace = 'public'::regnamespace"
    " UNION ALL"
    " SELECT c.relname, NULL, x.grantee::regrole::text, x.privilege_type, x.is_grantable"
    " FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) x"
    " WHERE c.relnamespace = 'public'::regnamespace"
)


def test_the_laptop_may_count_its_calls_from_0005_and_going_back_keeps_them() -> None:
    # On a server of its own: one that went back before may already lack a right.
    container, server = start_neon_like()
    try:
        upgrade(server.owner_url, "0004")
        with psycopg.connect(server.superuser_url, autocommit=True) as db:
            before = set(db.execute(RIGHTS))
            upgrade(server.owner_url, "0005")
            after = set(db.execute(RIGHTS))
            assert before < after
            columns = {
                *("trace_id", "draft_id", "project_id", "role", "provider", "model"),
                *("prompt_version", "input_tokens", "output_tokens", "latency_ms"),
                *("cost_usd_micros", "outcome", "error"),
            }
            assert after - before == {
                ("llm_calls", None, "fa_mcp", "SELECT", False),
                *(("llm_calls", column, "fa_mcp", "INSERT", False) for column in columns),
            }
            with db.transaction():
                as_role(db, "fa_mcp")
                assert db.execute("SELECT current_user").fetchone() == ("fa_mcp",)
                Repository(db).record_llm_call(TestModelCosts.call(5))
            downgrade(server.owner_url, "0004")
            assert set(db.execute(RIGHTS)) == before
            assert db.execute("SELECT count(*) FROM llm_calls").fetchone() == (1,)
    finally:
        container.stop()


class TestMigration:
    @pytest.fixture(autouse=True)
    def _back_at_the_newest(self, server: DatabaseUrls) -> Iterator[None]:
        """Also after a failure, so that the next test does not fail for its sake."""
        yield
        upgrade(server.owner_url)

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

    def test_it_refuses_a_claimed_draft_without_a_claim_time(self, server: DatabaseUrls) -> None:
        downgrade(server.owner_url, "0003")
        with psycopg.connect(server.superuser_url) as db:
            draft = insert_open_draft(db, 60002, "submit_unknown")
        with pytest.raises(Exception, match="a claimed draft has no claim time"):
            upgrade(server.owner_url)
        with psycopg.connect(server.superuser_url) as db:
            set_status(db, draft, "failed")
        upgrade(server.owner_url)

    def test_a_draft_committed_while_it_waits_is_still_checked(self, server: DatabaseUrls) -> None:
        downgrade(server.owner_url, "0003")
        with (
            psycopg.connect(server.superuser_url) as laptop,
            psycopg.connect(server.superuser_url, autocommit=True) as admin,
            ThreadPoolExecutor(1) as pool,
        ):
            draft = new_draft(laptop, insert_project(laptop, 60003), source="mcp")
            upgrading = pool.submit(upgrade, server.owner_url)
            try:
                wait_for_the_table_lock(admin)
            finally:
                laptop.commit()
            with pytest.raises(Exception, match="an unfinished draft has no revision"):
                upgrading.result(10)
            set_status(admin, draft, "cancelled")
        upgrade(server.owner_url)


def wait_for_the_table_lock(admin: Conn) -> None:
    """Until the upgrade waits for its lock on drafts."""
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if admin.execute(
            "SELECT 1 FROM pg_locks WHERE NOT granted AND relation = 'drafts'::regclass"
            " AND mode = 'AccessExclusiveLock'"
        ).fetchone():
            return
        time.sleep(0.02)
    raise AssertionError("the upgrade never waited for drafts")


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

    def test_the_wait_for_the_limit_counts_against_the_lifetime(self, server: DatabaseUrls) -> None:
        url = server.superuser_url
        with psycopg.connect(url) as setup:
            insert_project(setup, 61020)
            insert_project(setup, 61021)
        with (
            psycopg.connect(url) as first,
            psycopg.connect(url) as second,
            psycopg.connect(url, autocommit=True) as admin,
        ):
            as_role(first, "fa_mcp")
            as_role(second, "fa_mcp")
            laptop_draft(first, 61020)
            lasts = timedelta(hours=2, milliseconds=500)
            blocked = Blocked(second, lambda c: c.execute(INSERT, (61021, lasts)) and None)
            try:
                wait_until_blocked(admin, second.info.backend_pid)
                admin.execute("SELECT pg_sleep(0.6)")
                first.commit()
            finally:
                blocked.finish()
        assert refused_with(blocked) == "draft_laptop_expiry"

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
