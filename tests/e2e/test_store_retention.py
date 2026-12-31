"""What is deleted after its time and what stays, on a real database."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from freelancer_agent.store.migrate import upgrade
from freelancer_agent.store.repository import StoreError
from freelancer_agent.store.retention import Purged, RetentionRepository, preview, purge
from tests.e2e.test_store_login import create, keeping
from tests.fixtures.postgres import (
    DatabaseUrls,
    as_role,
    insert_draft,
    insert_project,
    reset_role,
    start_neon_like,
)

Conn = psycopg.Connection[Any]
HASH = "a" * 64
TABLES = ("pending_prompts", "approval_tokens", "approvals", "draft_revisions", "drafts")


def seen(db: Conn, project_id: int, days: int, client: int | None = None) -> None:
    """A project with a text that was first seen so many days ago."""
    insert_project(db, project_id)
    if client is not None:
        db.execute(
            "INSERT INTO clients (id, username, fetched_at) VALUES (%s, 'someone', now())"
            " ON CONFLICT DO NOTHING",
            (client,),
        )
    db.execute(
        "UPDATE projects SET title = 'A title', description = 'A text', client_id = %s,"
        " first_seen_at = now() - make_interval(days => %s) WHERE id = %s",
        (client, days, project_id),
    )
    db.execute(
        "INSERT INTO project_analyses (project_id, fit_score, skill_overlap, prompt_versions,"
        " trace_id) VALUES (%s, 80, 1, 'v', 't')",
        (project_id,),
    )


def drafted(db: Conn, project_id: int, days: int, status: Any = "rejected") -> str:
    """A draft with all that can belong to it, last touched so many days ago."""
    draft = insert_draft(db, project_id)
    db.execute("SET LOCAL session_replication_role = replica")  # Past the guards and triggers.
    db.execute(
        "INSERT INTO draft_revisions (draft_id, rev, amount_minor, currency, period_days, text,"
        " content_hash, author, floor_minor, ceiling_minor, exchange_rate)"
        " VALUES (%s, 1, 12000, 'USD', 3, 'A proposal.', %s, 'llm', 3000, 37500, 1)",
        (draft, HASH),
    )
    db.execute(
        "INSERT INTO approvals (draft_id, rev, content_hash, telegram_user_id,"
        " telegram_update_id, github_run_id) VALUES (%s, 1, %s, 1, 1, 1)",
        (draft, HASH),
    )
    db.execute(
        "INSERT INTO approval_tokens (token_hash, draft_id, rev, content_hash, action, expires_at)"
        " VALUES (%s, %s, 1, %s, 'approve', now())",
        (sha256(draft.encode()).hexdigest(), draft, HASH),
    )
    db.execute(
        "INSERT INTO pending_prompts (chat_id, draft_id, rev, action, expires_at)"
        " VALUES (1, %s, 1, 'edit_text', now())",
        (draft,),
    )
    db.execute(
        "UPDATE drafts SET status = %s, updated_at = now() - make_interval(days => %s)"
        " WHERE id = %s",
        (status, days, draft),
    )
    db.execute("SET LOCAL session_replication_role = origin")
    return draft


def as_reply(db: Conn, draft: str) -> str:
    db.execute("SET LOCAL session_replication_role = replica")
    db.execute(
        "UPDATE drafts SET kind = 'reply', thread_id = 7, project_id = NULL WHERE id = %s",
        (draft,),
    )
    db.execute("SET LOCAL session_replication_role = origin")
    return draft


def texts(db: Conn) -> dict[int, tuple[Any, ...]]:
    reset_role(db)
    rows = db.execute(
        "SELECT id, title, description, client_id, purged_at IS NOT NULL FROM projects"
    ).fetchall()
    return {row[0]: row[1:] for row in rows}


def sizes(db: Conn) -> list[int]:
    reset_role(db)
    query = sql.SQL("SELECT count(*) FROM {}")
    rows = [db.execute(query.format(sql.Identifier(name))).fetchone() for name in TABLES]
    return [row[0] for row in rows if row is not None]


@pytest.fixture
def repo(db: Conn) -> RetentionRepository:
    return RetentionRepository(db)


def test_a_project_without_a_draft_loses_its_text_after_90_days(
    db: Conn, repo: RetentionRepository
) -> None:
    seen(db, 1, 91, client=5)
    seen(db, 2, 89, client=6)
    db.execute("UPDATE projects SET disposition = 'skipped_low_fit' WHERE id = 1")
    as_role(db, "fa_maintenance")
    assert preview(repo) == Purged(projects=1, replies=0, clients=0, updates=0)
    assert purge(repo) == Purged(projects=1, replies=0, clients=1, updates=0)
    assert texts(db) == {1: (None, None, None, True), 2: ("A title", "A text", 6, False)}
    # What tells the runner that it has seen the project stays.
    kept = db.execute("SELECT disposition FROM projects WHERE id = 1").fetchone()
    assert kept == ("skipped_low_fit",)
    assert db.execute("SELECT project_id FROM project_analyses").fetchall() == [(2,)]
    assert db.execute("SELECT id FROM clients").fetchall() == [(6,)]
    assert db.execute("SELECT actor, event, project_id, details FROM audit_log").fetchall() == [
        ("system", "project_purged", 1, {"drafts": []}),
        ("system", "clients_purged", None, {"count": 1}),
    ]
    as_role(db, "fa_maintenance")
    assert purge(repo) == Purged(0, 0, 0, 0)


def test_the_last_draft_decides_and_goes_with_all_that_belongs_to_it(
    db: Conn, repo: RetentionRepository
) -> None:
    for project, ages in ((1, (200, 91)), (2, (200, 89))):
        seen(db, project, 300)
        for age, status in zip(ages, ("rejected", "submitted"), strict=True):
            drafted(db, project, age, status)
    as_role(db, "fa_maintenance")
    # That another project is due says nothing about this one.
    assert repo.purge_project(2) is False
    assert purge(repo).projects == 1
    assert (texts(db)[1][3], texts(db)[2][3]) == (True, False)
    assert db.execute("SELECT DISTINCT project_id FROM drafts").fetchall() == [(2,)]
    assert sizes(db) == [2] * 5


def test_a_draft_that_is_not_finished_is_never_deleted(db: Conn, repo: RetentionRepository) -> None:
    seen(db, 1, 300)
    draft = drafted(db, 1, 200, "awaiting_approval")
    as_role(db, "fa_maintenance")
    assert purge(repo).projects == 0
    assert repo.purge_project(1) is False
    with pytest.raises(StoreError):  # The database refuses it as well.
        repo.purge_replies([draft])
    assert sizes(db) == [1] * 5


def test_what_the_laptop_adds_to_a_purged_project_goes_too(
    db: Conn, repo: RetentionRepository
) -> None:
    seen(db, 1, 300)
    as_role(db, "fa_maintenance")
    assert purge(repo).projects == 1
    reset_role(db)
    drafted(db, 1, 89)
    as_role(db, "fa_maintenance")
    assert purge(repo).projects == 0
    reset_role(db)
    db.execute("SET LOCAL session_replication_role = replica")
    db.execute("UPDATE drafts SET updated_at = now() - interval '91 days' WHERE project_id = 1")
    db.execute("SET LOCAL session_replication_role = origin")
    as_role(db, "fa_maintenance")
    assert (purge(repo).projects, purge(repo).projects) == (1, 0)
    assert sizes(db) == [0] * 5


def test_an_analysis_the_laptop_adds_to_a_purged_project_goes_too(
    db: Conn, repo: RetentionRepository
) -> None:
    seen(db, 1, 300)
    as_role(db, "fa_maintenance")
    assert purge(repo).projects == 1
    reset_role(db)
    db.execute(
        "INSERT INTO project_analyses (project_id, fit_score, skill_overlap, prompt_versions,"
        " trace_id) VALUES (1, 80, 1, 'v', 't')"
    )
    db.execute("UPDATE projects SET purged_at = '2026-12-01T00:00Z' WHERE id = 1")
    as_role(db, "fa_maintenance")
    assert (purge(repo).projects, purge(repo).projects) == (1, 0)
    reset_role(db)
    assert db.execute("SELECT count(*) FROM project_analyses").fetchone() == (0,)
    # When the text of the client went is still known.
    kept = db.execute("SELECT purged_at < '2026-12-02T00:00Z' FROM projects").fetchone()
    assert kept == (True,)


def test_one_step_that_fails_does_not_stop_the_others(
    db: Conn, repo: RetentionRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    for project in (1, 2):
        seen(db, project, 300, client=project)
        drafted(db, project, 200)
    real = repo._delete_drafts  # pyright: ignore[reportPrivateUsage]
    calls: list[object] = []

    def once(draft_ids: Sequence[str]) -> None:
        calls.append(draft_ids)
        if len(calls) == 1:
            raise errors.LockNotAvailable
        real(draft_ids)

    monkeypatch.setattr(repo, "_delete_drafts", once)
    as_role(db, "fa_maintenance")
    assert purge(repo) == Purged(projects=1, replies=0, clients=1, updates=0, failed=1)
    assert [row[3] for row in texts(db).values()].count(True) == 1


def test_a_client_stays_while_a_project_still_has_it(db: Conn, repo: RetentionRepository) -> None:
    seen(db, 1, 91, client=5)
    seen(db, 2, 10, client=5)
    as_role(db, "fa_maintenance")
    assert purge(repo) == Purged(projects=1, replies=0, clients=0, updates=0)


def test_replies_without_a_project_and_old_updates(db: Conn, repo: RetentionRepository) -> None:
    seen(db, 1, 1)
    old = as_reply(db, drafted(db, 1, 91))
    kept = {
        as_reply(db, drafted(db, 1, 89)),
        as_reply(db, drafted(db, 1, 200, "awaiting_approval")),
    }
    db.execute(
        "INSERT INTO telegram_updates (update_id, kind, created_at) VALUES"
        " (1, 'tap', now() - interval '31 days'), (2, 'tap', now() - interval '29 days')"
    )
    as_role(db, "fa_maintenance")
    assert preview(repo) == Purged(projects=0, replies=1, clients=0, updates=1)
    assert purge(repo) == Purged(projects=0, replies=1, clients=0, updates=1)
    reset_role(db)
    noted = db.execute("SELECT event, details FROM audit_log ORDER BY id").fetchall()
    assert noted == [
        ("replies_purged", {"drafts": [old]}),
        ("updates_purged", {"count": 1}),
    ]
    assert {row[0] for row in db.execute("SELECT id::text FROM drafts").fetchall()} == kept
    assert db.execute("SELECT update_id FROM telegram_updates").fetchall() == [(2,)]


@pytest.fixture(scope="module")
def own_database() -> Iterator[DatabaseUrls]:
    """For what has to be committed: the other tests share theirs."""
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url)
        yield database
    finally:
        container.stop()


def login(database: DatabaseUrls, group: str, name: str, folder: Path) -> str:
    made = create(database.owner_url, group, name, keep=keeping(folder))
    assert made.returncode == 0, made.stderr
    return (folder / "kept").read_text()


def command(address: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FA_")}
    env |= {"FA_DATABASE_URL": address, "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring"}
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "freelancer_agent.store.retention", *arguments],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_command_deletes_only_when_told_to(own_database: DatabaseUrls, tmp_path: Path) -> None:
    with psycopg.connect(own_database.superuser_url, autocommit=True) as db:
        seen(db, 1, 91, client=5)
        address = login(own_database, "fa_maintenance", "cleaner", tmp_path)
        looked = command(address)
        said = "would delete: projects 1, replies 0, clients 0, telegram updates 0\n"
        assert (looked.returncode, looked.stdout) == (0, said)
        assert texts(db)[1][0] == "A title"
        # A project somebody works on is left for the next run, without waiting for it.
        with db.transaction():
            db.execute("SELECT 1 FROM projects WHERE id = 1 FOR KEY SHARE")
            assert "projects 0" in command(address, "--delete").stdout
        done = command(address, "--delete")
        said = "deleted: projects 1, replies 0, clients 1, telegram updates 0\n"
        assert (done.returncode, done.stdout) == (0, said)
        assert texts(db)[1] == (None, None, None, True)
        assert command(address, "--force").returncode == 2


def test_another_login_is_refused(own_database: DatabaseUrls, tmp_path: Path) -> None:
    addresses = [
        login(own_database, group, f"other_{group}", tmp_path)
        for group in ("fa_drafter", "fa_approver", "fa_mcp")
    ]
    for address in (*addresses, own_database.owner_url, own_database.superuser_url):
        done = command(address, "--delete")
        assert (done.returncode, "must belong to fa_maintenance" in done.stderr) == (1, True)


@pytest.mark.parametrize(
    "more",
    [
        "ALTER ROLE {} CREATEROLE",
        "ALTER ROLE {} BYPASSRLS",
        "GRANT pg_read_all_data TO {}",
        # It could switch to it, though it does not have its rights at first.
        "GRANT fa_drafter TO {} WITH INHERIT FALSE",
        "GRANT fa_maintenance TO {} WITH ADMIN OPTION",
    ],
)
def test_a_login_with_any_other_right_is_refused(
    own_database: DatabaseUrls, tmp_path: Path, more: LiteralString
) -> None:
    name = f"more_{sha256(more.encode()).hexdigest()[:8]}"
    address = login(own_database, "fa_maintenance", name, tmp_path)
    with psycopg.connect(own_database.superuser_url, autocommit=True) as db:
        db.execute(sql.SQL(more).format(sql.Identifier(name)))
    done = command(address, "--delete")
    assert (done.returncode, "must belong to fa_maintenance" in done.stderr) == (1, True)


FORBIDDEN: tuple[LiteralString, ...] = (
    "INSERT INTO approvals DEFAULT VALUES",
    "INSERT INTO approval_tokens DEFAULT VALUES",
    "INSERT INTO drafts DEFAULT VALUES",
    "INSERT INTO draft_revisions DEFAULT VALUES",
    "UPDATE drafts SET status = 'approved' WHERE current_rev = 1",
    "UPDATE runtime_state SET paused = false WHERE id = 1",
    "UPDATE audit_log SET event = 'x' WHERE id = 1",
    "DELETE FROM audit_log WHERE id = 1",
    "CREATE TABLE mine (id int)",
    "CREATE ROLE another",
)


def test_the_login_can_neither_bid_nor_change_a_draft_or_the_log(
    own_database: DatabaseUrls, tmp_path: Path
) -> None:
    address = login(own_database, "fa_maintenance", "second_cleaner", tmp_path)
    with psycopg.connect(address, autocommit=True) as db:
        for statement in FORBIDDEN:
            with pytest.raises(errors.InsufficientPrivilege):
                db.execute(statement)
