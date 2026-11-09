"""Run database migrations with Alembic, configured in code (no alembic.ini).

Migrations run as the database owner, whose URL is the ``database_owner_url``
secret (environment ``FA_DATABASE_OWNER_URL`` or Windows Credential Manager). The
running application never uses that role.

    uv run python -m freelancer_agent.store.migrate upgrade [revision]
    uv run python -m freelancer_agent.store.migrate current
    uv run python -m freelancer_agent.store.migrate downgrade <revision> --destroy-data

Downgrade deletes data. It refuses to run without ``--destroy-data``; after go
live, roll back with a Neon point in time restore or a forward fix instead.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from freelancer_agent.config import ConfigError, require_secret

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
DESTROY_FLAG = "--destroy-data"
_SCHEMES = ("postgresql+psycopg://", "postgresql://", "postgres://")


def sqlalchemy_url(database_url: str) -> str:
    """Point SQLAlchemy at the psycopg 3 driver for a plain postgres URL."""
    for prefix in _SCHEMES:
        if database_url.startswith(prefix):
            return "postgresql+psycopg://" + database_url.removeprefix(prefix)
    raise ConfigError("database URL must start with postgresql:// or postgres://")


def alembic_config(database_url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser interpolation treats % specially; URL encoded passwords contain it.
    config.set_main_option("sqlalchemy.url", sqlalchemy_url(database_url).replace("%", "%%"))
    return config


def upgrade(database_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(database_url), revision)


def downgrade(database_url: str, revision: str) -> None:
    command.downgrade(alembic_config(database_url), revision)


def current(database_url: str) -> None:
    command.current(alembic_config(database_url), verbose=True)


def main(argv: list[str]) -> int:
    """CLI entry point; returns a process exit code."""
    usage_error = _usage_error(argv)
    if usage_error is not None:
        sys.stderr.write(f"{usage_error}\n\n{__doc__}")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        url = require_secret("database_owner_url").get_secret_value()
    except ConfigError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 1
    action = argv[0]
    if action == "upgrade":
        upgrade(url, argv[1] if len(argv) > 1 else "head")
    elif action == "downgrade":
        downgrade(url, argv[1])
    else:
        current(url)
    return 0


def _usage_error(argv: list[str]) -> str | None:
    """Pure argument validation, so the CLI is testable without a database."""
    if not argv:
        return "error: missing command"
    action, rest = argv[0], argv[1:]
    if action == "upgrade" and len(rest) <= 1:
        return None
    if action == "current" and not rest:
        return None
    if action == "downgrade":
        if len(rest) != 2 or rest[1] != DESTROY_FLAG:
            return f"error: downgrade needs a revision and {DESTROY_FLAG} (it deletes data)"
        return None
    return f"error: unexpected arguments: {' '.join(argv)}"


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
