"""Run database migrations with Alembic, configured in code (no alembic.ini).

Migrations run as the database owner, whose URL is the ``database_owner_url``
secret (environment ``FA_DATABASE_OWNER_URL`` or Windows Credential Manager). The
running application never uses that role.

    uv run python -m freelancer_agent.store.migrate upgrade
    uv run python -m freelancer_agent.store.migrate downgrade <revision>
    uv run python -m freelancer_agent.store.migrate current
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from freelancer_agent.config import ConfigError, require_secret

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def sqlalchemy_url(database_url: str) -> str:
    """Point SQLAlchemy at the psycopg 3 driver for a plain postgres URL."""
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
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
    if not argv or argv[0] not in {"upgrade", "downgrade", "current"}:
        print(__doc__)
        return 2
    url = require_secret("database_owner_url").get_secret_value()
    if argv[0] == "upgrade":
        upgrade(url, argv[1] if len(argv) > 1 else "head")
    elif argv[0] == "downgrade":
        if len(argv) < 2:
            print("downgrade needs a target revision, for example base")
            return 2
        downgrade(url, argv[1])
    else:
        current(url)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
