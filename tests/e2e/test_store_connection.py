"""The runner's real connection: its own login, committed work, and bounded waits."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import psycopg
import pytest
from pydantic import SecretStr

from freelancer_agent.pipeline.cards import CardOutcome, CardResult
from freelancer_agent.store.connection import connect
from freelancer_agent.store.migrate import upgrade
from freelancer_agent.store.repository import Repository, StoreError
from freelancer_agent.telegram.render import StatusNote
from tests.e2e.test_pipeline_cards import PROPOSAL, service
from tests.e2e.test_store_repository import ACME, bid_draft, project
from tests.fixtures.llm_service import Sleeps
from tests.fixtures.postgres import start_neon_like
from tests.fixtures.telegram_stub import StubTelegram

Conn = psycopg.Connection[Any]


@pytest.fixture(scope="module")
def urls() -> Iterator[tuple[str, SecretStr]]:
    """The superuser's URL, and that of a login that is only a member of fa_drafter."""
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url)
        with psycopg.connect(database.superuser_url, autocommit=True) as admin:
            admin.execute("CREATE ROLE runner LOGIN PASSWORD 'throwaway' IN ROLE fa_drafter")
        parts = urlsplit(database.superuser_url)
        yield (
            database.superuser_url,
            SecretStr(f"postgresql://runner:throwaway@{parts.hostname}:{parts.port}/app"),
        )
    finally:
        container.stop()


@pytest.fixture
def admin(urls: tuple[str, SecretStr]) -> Iterator[Conn]:
    with psycopg.connect(urls[0]) as connection:
        yield connection
        connection.rollback()
        connection.execute("UPDATE drafts SET status = 'cancelled' WHERE status LIKE 'await%'")


@pytest.fixture
def runner(urls: tuple[str, SecretStr], admin: Conn) -> Iterator[Conn]:
    del admin  # its cleanup must run after this connection is closed
    with connect(urls[1], lock_timeout_s=0.2) as connection:
        yield connection


def new_draft(repo: Repository, project_id: int) -> str:
    stored = project(id=project_id)
    repo.upsert_project(stored, ACME)
    return repo.create_bid_draft(bid_draft(stored, PROPOSAL)).draft_id


def test_a_schema_named_like_the_login_hides_no_table(urls: tuple[str, SecretStr]) -> None:
    with psycopg.connect(urls[0], autocommit=True) as admin:
        admin.execute("CREATE SCHEMA runner")
        admin.execute("CREATE VIEW runner.runtime_state AS SELECT true AS paused, 'forged' AS by")
        admin.execute("GRANT USAGE ON SCHEMA runner TO PUBLIC")
        admin.execute("GRANT SELECT ON runner.runtime_state TO PUBLIC")
        real = admin.execute("SELECT 'public.runtime_state'::regclass::oid").fetchone()
    with connect(urls[1]) as connection:
        found = connection.execute("SELECT 'runtime_state'::regclass::oid").fetchone()
    assert found == real


def test_every_wait_is_bounded(urls: tuple[str, SecretStr]) -> None:
    with connect(urls[1]) as connection:
        shown = [
            connection.execute("SELECT current_setting(%s)", (name,)).fetchone()
            for name in (
                "lock_timeout",
                "statement_timeout",
                "idle_in_transaction_session_timeout",
            )
        ]
    assert shown == [("5s",), ("30s",), ("1min",)]


def test_each_operation_is_committed(runner: Conn, admin: Conn) -> None:
    draft_id = new_draft(Repository(runner), 1)
    row = admin.execute("SELECT status FROM drafts WHERE id = %s", (draft_id,)).fetchone()
    assert row == ("awaiting_approval",)


def test_a_failed_connection_says_nothing_secret(urls: tuple[str, SecretStr]) -> None:
    wrong = SecretStr(urls[1].get_secret_value().replace("throwaway", "not-the-word"))
    with pytest.raises(StoreError, match="connect failed") as failed:
        connect(wrong)
    text = str(failed.value)
    assert "not-the-word" not in text
    assert "runner" not in text
    assert failed.value.__context__ is None


def test_a_locked_draft_does_not_hold_up_the_other_cards(
    runner: Conn, admin: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
) -> None:
    repo = Repository(runner)
    locked, free = new_draft(repo, 11), new_draft(repo, 12)
    admin.execute("SELECT 1 FROM drafts WHERE id = %s FOR UPDATE", (locked,))
    cards = service(repo, telegram_stub, sleeps)
    assert cards.show_pending() == [
        CardOutcome(locked, CardResult.STORE_FAILED, "55P03"),
        CardOutcome(free, CardResult.SENT),
    ]
    assert len(telegram_stub.calls) == 1
    admin.rollback()
    assert cards.show_pending() == [CardOutcome(locked, CardResult.SENT)]


def test_an_ending_the_database_refuses_does_not_stop_the_pass(
    runner: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
) -> None:
    repo = Repository(runner)
    waiting = new_draft(repo, 21)
    outcomes = service(repo, telegram_stub, sleeps).show_pending(
        endings=[("not-a-uuid", StatusNote.EXPIRED)]
    )
    assert outcomes == [
        CardOutcome("not-a-uuid", CardResult.STORE_FAILED, "22P02"),
        CardOutcome(waiting, CardResult.SENT),
    ]


def test_a_missing_grant_stops_the_pass(
    runner: Conn, admin: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
) -> None:
    repo = Repository(runner)
    new_draft(repo, 41)
    admin.execute("REVOKE INSERT ON approval_tokens FROM fa_drafter")
    admin.commit()
    try:
        with pytest.raises(StoreError, match="42501"):
            service(repo, telegram_stub, sleeps).show_pending()
    finally:
        admin.execute("GRANT INSERT ON approval_tokens TO fa_drafter")
        admin.commit()
    assert telegram_stub.calls == []


def test_a_lost_connection_stops_the_pass(
    runner: Conn, telegram_stub: StubTelegram, sleeps: Sleeps
) -> None:
    repo = Repository(runner)
    draft_id = new_draft(repo, 31)
    cards = service(repo, telegram_stub, sleeps)
    runner.close()
    with pytest.raises(StoreError, match="read card source"):
        cards.show_pending(endings=[(draft_id, StatusNote.EXPIRED)])
    assert telegram_stub.calls == []
