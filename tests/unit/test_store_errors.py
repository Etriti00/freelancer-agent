from __future__ import annotations

import psycopg
import pytest

from freelancer_agent.store.repository import StoreError, store_failure


def refusal(sqlstate: str) -> StoreError:
    return StoreError("test", store_failure(psycopg.errors.lookup(sqlstate)()))


@pytest.mark.parametrize(
    "sqlstate", ["55P03", "57014", "40001", "40P01", "22P02", "22003", "23514", "23505"]
)
def test_a_refusal_about_one_row_leaves_the_others_alone(sqlstate: str) -> None:
    error = refusal(sqlstate)
    assert (error.sqlstate, error.about_one_row) == (sqlstate, True)


@pytest.mark.parametrize("sqlstate", ["42501", "42P01", "42703", "53100", "57P01", "25006"])
def test_a_refusal_that_would_hit_every_row_is_not_one(sqlstate: str) -> None:
    error = refusal(sqlstate)
    assert (error.sqlstate, error.about_one_row) == (sqlstate, False)


def test_a_lost_connection_is_not_about_one_row() -> None:
    error = StoreError("test", store_failure(psycopg.OperationalError()))
    assert (error.sqlstate, error.about_one_row) == (None, False)
