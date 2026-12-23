"""The buttons that confirm /pause and /resume, and the numbers of /status."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

import psycopg
import pytest

from freelancer_agent.store.decisions import DecisionRepository, Status, TapResult
from freelancer_agent.telegram.tokens import mint_token
from tests.e2e.test_store_decisions import (
    Conn,
    approver_login,
    as_owner,
    card,
    rows,
    tap,
    unused,
)
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.hourly_world import World, server, world
from tests.fixtures.postgres import as_role, insert_project, reset_role

__all__ = ["server", "world"]


@pytest.fixture
def repo(db: Conn) -> DecisionRepository:
    as_role(db, "fa_approver")
    return DecisionRepository(db)


def test_an_offer_changes_nothing_until_its_button_is_tapped(
    db: Conn, repo: DecisionRepository
) -> None:
    _, digest = mint_token()
    repo.offer_switch("pause", digest, 77)
    assert not repo.status().paused
    ((action, minutes),) = rows(
        db,
        "SELECT action, round(extract(epoch FROM expires_at - clock_timestamp()) / 60)"
        " FROM approval_tokens",
    )
    assert (action, minutes) == ("pause", 10)
    noted = "SELECT actor, details FROM audit_log WHERE event = 'switch_offered'"
    assert rows(db, noted) == [("owner", {"action": "pause", "github_run_id": 77})]
    assert repo.apply_tap(tap(digest)).result == TapResult.PAUSED
    assert repo.status().paused


@pytest.mark.parametrize(
    ("action", "other", "done"),
    [("pause", "resume", TapResult.PAUSED), ("resume", "pause", TapResult.RESUMED)],
)
def test_a_confirmation_ends_only_older_ones_of_its_kind(
    db: Conn, repo: DecisionRepository, action: str, other: str, done: TapResult
) -> None:
    """Commands can be forged, and none may take the owner's button for the opposite."""
    card(db)
    old, new, opposite = (mint_token()[1] for _ in range(3))
    repo.offer_switch(action, old, 77)
    repo.offer_switch(action, new, 78)
    repo.offer_switch(other, opposite, 79)
    # The four of the card, and one for each action.
    assert unused(db) == 6
    assert repo.apply_tap(tap(old, 1)).result == TapResult.OUTDATED
    assert repo.apply_tap(tap(new, 2)).result == done
    assert unused(db) == 5


@pytest.mark.parametrize(
    ("action", "digest", "run"),
    [("approve", "a" * 64, 1), ("pause", "raw", 1), ("pause", "a" * 64, 0)],
)
def test_nothing_else_can_be_offered(
    db: Conn, repo: DecisionRepository, action: str, digest: str, run: int
) -> None:
    with pytest.raises(ValueError, match=r"only|SHA|positive"):
        repo.offer_switch(action, digest, run)
    assert rows(db, "SELECT 1 FROM approval_tokens") == []


def queued[T](world: World, *jobs: Callable[[DecisionRepository], T]) -> list[T]:
    """Each job on a connection of its own. All wait for the switch, in this order."""
    approver = approver_login(world)
    waiting = (
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE usename = 'approver' AND wait_event_type = 'Lock'"
    )

    def run(job: Callable[[DecisionRepository], T]) -> T:
        with psycopg.connect(approver, autocommit=True) as db:
            return job(DecisionRepository(db))

    started: list[Future[T]] = []
    with ThreadPoolExecutor(len(jobs)) as pool:
        with world.admin.transaction():
            world.admin.execute("SELECT 1 FROM runtime_state FOR UPDATE")
            for job in jobs:
                started.append(pool.submit(run, job))
                deadline = time.monotonic() + 15
                while rows(world.admin, waiting) != [(len(started),)]:
                    assert time.monotonic() < deadline, "the job should wait for the switch"
                    # The view is a snapshot, kept until the transaction ends or this.
                    world.admin.execute("SELECT pg_stat_clear_snapshot()")
                    time.sleep(0.02)
        return [one.result() for one in started]


def test_two_commands_at_once_leave_one_button(world: World) -> None:
    (_, old), (_, new) = mint_token(), mint_token()
    queued(
        world,
        lambda repo: repo.offer_switch("pause", old, 77),
        lambda repo: repo.offer_switch("pause", new, 78),
    )
    live = "SELECT token_hash FROM approval_tokens WHERE used_at IS NULL"
    assert rows(world.admin, live) == [(new,)]


def test_a_tap_and_a_new_command_cannot_block_each_other(world: World) -> None:
    (_, old), (_, new) = mint_token(), mint_token()
    queued(world, lambda repo: repo.offer_switch("pause", old, 77))
    results = queued(
        world,
        lambda repo: repo.offer_switch("pause", new, 78),
        lambda repo: repo.apply_tap(tap(old)).result,
    )
    assert results == [None, TapResult.OUTDATED]
    assert rows(world.admin, "SELECT paused FROM runtime_state") == [(False,)]


def test_the_status_counts_what_still_matters(db: Conn, repo: DecisionRepository) -> None:
    assert repo.status() == Status(False, 0, 0, 0, None, None)
    reset_role(db)
    for n, status in enumerate(("awaiting_approval", "awaiting_approval", "approved"), start=1):
        insert_open_draft(db, n, status)
    insert_open_draft(db, 4, "submitting")
    insert_open_draft(db, 5, "submit_unknown")
    insert_project(db, 6)
    # A chat reply is no bid, wherever it stands.
    insert_open_draft(db, 7, "awaiting_approval")
    insert_open_draft(db, 8, "approved")
    insert_open_draft(db, 9, "submitting")
    as_owner(
        db,
        "SET LOCAL session_replication_role = replica;"
        " UPDATE drafts SET kind = 'reply', thread_id = 5 WHERE project_id > 6;"
        " SET LOCAL session_replication_role = origin;"
        "UPDATE drafts SET expires_at = now() - interval '1 minute' WHERE project_id = 1;"
        " INSERT INTO runs (kind, started_at, outcome) VALUES"
        " ('hourly', '2026-12-23 10:00+00', 'ok'), ('hourly', '2026-12-23 11:00+00', 'discover:x'),"
        " ('event', '2026-12-23 12:00+00', 'ok')",
    )
    found = repo.status()
    assert (found.waiting, found.approved, found.unconfirmed) == (1, 1, 2)
    assert found.last_run is not None
    assert (found.last_run.hour, found.last_outcome) == (11, "discover:x")
