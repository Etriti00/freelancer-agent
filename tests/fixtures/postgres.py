"""Real PostgreSQL in a throwaway container (same major version as Neon, 18)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from psycopg import sql
from testcontainers.community.postgres import PostgresContainer

from freelancer_agent.store.migrate import upgrade

POSTGRES_IMAGE = "postgres:18-alpine"


def start_postgres() -> PostgresContainer:
    container = PostgresContainer(POSTGRES_IMAGE, driver=None)
    container.start()
    return container


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[str]:
    """One migrated database for the session; tests isolate through rollbacks."""
    container = start_postgres()
    try:
        url = container.get_connection_url()
        upgrade(url)
        yield url
    finally:
        container.stop()


@pytest.fixture
def db(migrated_db_url: str) -> Iterator[psycopg.Connection[Any]]:
    """A connection whose whole test runs in one transaction that is rolled back."""
    with psycopg.connect(migrated_db_url) as connection:
        try:
            yield connection
        finally:
            connection.rollback()


def as_role(connection: psycopg.Connection[Any], role: str) -> None:
    """Act as an application role for the rest of the test transaction."""
    connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))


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
    status: str = "awaiting_approval",
    source: str = "runner",
) -> str:
    row = connection.execute(
        "INSERT INTO drafts (kind, project_id, status, source, expires_at)"
        " VALUES ('bid', %s, %s, %s, now() + interval '12 hours') RETURNING id::text",
        (project_id, status, source),
    ).fetchone()
    assert row is not None
    return row[0]
