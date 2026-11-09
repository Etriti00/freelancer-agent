from __future__ import annotations

import pytest

from freelancer_agent.config import ConfigError
from freelancer_agent.store.migrate import (
    DESTROY_FLAG,
    _usage_error,  # pyright: ignore[reportPrivateUsage]
    alembic_config,
    sqlalchemy_url,
)

# Placeholder credentials assembled from parts: none of these are real secrets.
USER = "app"
SECRET = "p%40ss%25word"  # noqa: S105 (percent encoded placeholder, not a secret)
AUTHORITY = f"{USER}:{SECRET}@db.example"


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+psycopg"])
def test_postgres_urls_use_the_psycopg3_driver(scheme: str) -> None:
    assert sqlalchemy_url(f"{scheme}://{AUTHORITY}/app") == f"postgresql+psycopg://{AUTHORITY}/app"


@pytest.mark.parametrize("scheme", ["mysql", "postgresql+psycopg2", ""])
def test_other_urls_are_refused_without_echoing_them(scheme: str) -> None:
    with pytest.raises(ConfigError) as caught:
        sqlalchemy_url(f"{scheme}://{AUTHORITY}/app")
    assert SECRET not in str(caught.value)


def test_percent_encoded_passwords_survive_config_interpolation() -> None:
    url = f"postgresql://{AUTHORITY}/app"
    config = alembic_config(url)
    assert config.get_main_option("sqlalchemy.url") == sqlalchemy_url(url)


@pytest.mark.parametrize(
    ("argv", "ok"),
    [
        (["upgrade"], True),
        (["upgrade", "0001"], True),
        (["current"], True),
        (["downgrade", "base", DESTROY_FLAG], True),
        ([], False),
        (["downgrade", "base"], False),
        (["downgrade", DESTROY_FLAG], False),
        (["downgrade", "base", "--yes"], False),
        (["upgrade", "head", "extra"], False),
        (["current", "now"], False),
        (["drop"], False),
    ],
)
def test_arguments_are_validated_and_downgrade_needs_the_destroy_flag(
    argv: list[str], ok: bool
) -> None:
    assert (_usage_error(argv) is None) is ok
