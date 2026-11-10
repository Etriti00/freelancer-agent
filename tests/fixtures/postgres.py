"""Real PostgreSQL in a throwaway container, set up the way Neon is.

Neon's owner role is not a superuser: it owns the database and may create roles.
Migrations here run as such an owner, so anything that would need a superuser
fails in tests before it fails on Neon. Assertions connect as the container
superuser, which can act as any application role with SET ROLE.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
import pytest
from psycopg import sql
from testcontainers.community.postgres import PostgresContainer

from freelancer_agent.store.migrate import upgrade

POSTGRES_IMAGE = "postgres:18-alpine"
OWNER = "app_owner"
OWNER_PASSWORD = "owner-test-password"  # noqa: S105 (throwaway container)
APP_DB = "app"


@dataclass(frozen=True)
class DatabaseUrls:
    owner_url: str
    superuser_url: str


def _with_credentials(url: str, user: str, password: str, database: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    if ":" in host:
        host = f"[{host}]"  # IPv6 literal
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, f"/{quote(database, safe='')}", "", ""))


def start_neon_like() -> tuple[PostgresContainer, DatabaseUrls]:
    """A server with a non superuser CREATEROLE owner that owns the app database."""
    container = PostgresContainer(POSTGRES_IMAGE, driver=None)
    container.start()
    try:
        admin_url = container.get_connection_url()
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}").format(
                    sql.Identifier(OWNER), sql.Literal(OWNER_PASSWORD)
                )
            )
            admin.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(APP_DB), sql.Identifier(OWNER)
                )
            )
    except BaseException:
        container.stop()  # do not leak a running container when setup fails
        raise
    parts = urlsplit(admin_url)
    return container, DatabaseUrls(
        owner_url=_with_credentials(admin_url, OWNER, OWNER_PASSWORD, APP_DB),
        superuser_url=_with_credentials(
            admin_url, parts.username or "", parts.password or "", APP_DB
        ),
    )


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[DatabaseUrls]:
    """One migrated database for the session; tests isolate through rollbacks."""
    container, database = start_neon_like()
    try:
        upgrade(database.owner_url)
        yield database
    finally:
        container.stop()


@pytest.fixture
def db(migrated_database: DatabaseUrls) -> Iterator[psycopg.Connection[Any]]:
    """A connection whose whole test runs in one transaction that is always rolled back.

    The connection is in autocommit mode and the outer block forces a rollback, so
    every ``connection.transaction()`` inside a test is a savepoint and nothing a
    test does can ever be committed, even when an expected failure does not happen.
    """
    with (
        psycopg.connect(migrated_database.superuser_url, autocommit=True) as connection,
        connection.transaction(force_rollback=True),
    ):
        yield connection


def as_role(connection: psycopg.Connection[Any], role: str) -> None:
    """Act as an application role for the rest of the test transaction."""
    connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))


def reset_role(connection: psycopg.Connection[Any]) -> None:
    connection.execute("RESET ROLE")


def insert_project(connection: psycopg.Connection[Any], project_id: int = 4242) -> int:
    connection.execute(
        "INSERT INTO projects (id, type, budget_min_minor, budget_max_minor, currency,"
        " exchange_rate, bid_count, submitted_at, status)"
        " VALUES (%s, 'fixed', 3000, 25000, 'USD', 1, 3, now(), 'active')",
        (project_id,),
    )
    return project_id


def insert_draft(
    connection: psycopg.Connection[Any],
    project_id: int,
    *,
    status: Literal["awaiting_approval", "rejected", "expired", "cancelled"] = (
        "awaiting_approval"
    ),
    source: str = "runner",
) -> str:
    """Insert a waiting draft; a different ``status`` is reached by one allowed move.

    New drafts always start awaiting approval (the 0002 guard), so a test that
    needs a finished draft moves it along an edge the status machine allows.
    """
    row = connection.execute(
        "INSERT INTO drafts (kind, project_id, source, expires_at)"
        " VALUES ('bid', %s, %s, now() + interval '12 hours') RETURNING id::text",
        (project_id, source),
    ).fetchone()
    assert row is not None
    if status != "awaiting_approval":
        connection.execute("UPDATE drafts SET status = %s WHERE id = %s", (status, row[0]))
    return row[0]
