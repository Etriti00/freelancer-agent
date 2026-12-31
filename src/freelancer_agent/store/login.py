"""Create a database login for one part of the system, without anybody seeing its password.

    uv run python -m freelancer_agent.store.login <group> <name> -- <command> ...

The group is one of the roles of the migrations, such as ``fa_drafter``; the login can do
what that role may and nothing else. The command is what keeps the address of the login,
such as ``gh secret set FA_DATABASE_URL --env runner``. It gets the address on its input,
so that no window, file or history has it. If it fails, the login is removed again.

Runs as the owner of the database, like the migrations: ``FA_DATABASE_OWNER_URL`` holds
its address for this one command. To change a password, create a login with another name,
use it, and then remove the old one with ``DROP ROLE``.

The server gets the password itself and not a hash of it, since Neon refuses a hash. It
can keep the statement in its log or in ``pg_stat_statements``, where the owner and roles
made in the console of Neon can read it; each of these can do more than the login anyway.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Sequence
from typing import Final

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from freelancer_agent.config import ConfigError, require_secret, secret_env_var
from freelancer_agent.store.connection import Connection, connect
from freelancer_agent.store.repository import StoreError, store_failure

GROUPS: Final = ("fa_drafter", "fa_approver", "fa_mcp", "fa_maintenance")
# None may look like a group, and ``pg_`` is refused by the server.
_NAME: Final = re.compile(r"(?!fa_|pg_)[a-z][a-z0-9_]{2,40}")
_KEEP_TIMEOUT_S: Final = 60
# A command can store the address and fail after that.
_REMOVED: Final = (
    "The login was removed. If its address was stored all the same, it does not work,"
    " so run this again"
)


class NotKeptError(Exception):
    """The command did not take the address. The message says if the login is gone."""


def create_login(owner: SecretStr, group: str, name: str, keep: Sequence[str]) -> None:
    """A login that works and whose address ``keep`` has taken, or no login."""
    program = shutil.which(keep[0])
    if program is None:
        raise NotKeptError(f"there is no program {keep[0]}. No login was made.")
    password = secrets.token_urlsafe(32)
    with connect(owner) as connection:  # Refuses an address it cannot read.
        # From the parts as libpq reads them: a URL can name its user and password a second
        # time, as ``?user=``, and with those the rights of the owner would be handed on.
        # Port and database can come from the environment here, but not where it is used.
        parts = conninfo_to_dict(owner.get_secret_value()) | {
            "port": connection.info.port,
            "dbname": connection.info.dbname,
            "user": name,
            "password": password,
        }
        address = SecretStr(make_conninfo("", **parts))
        create = sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}")
        _run(
            connection,
            "create login",
            create.format(sql.Identifier(name), sql.Literal(password), sql.Identifier(group)),
        )
    kept = False
    try:
        connect(address).close()
        _hand_over(address, [program, *keep[1:]])
        kept = True
    finally:
        if not kept:
            _remove(owner, name)


def _remove(owner: SecretStr, name: str) -> None:
    """Over a new connection, since the command can take a minute and lines get lost."""
    try:
        with connect(owner) as connection:
            _run(connection, "drop login", sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
    except StoreError as error:
        raise NotKeptError(
            f"The login {name} is still there. Remove it with DROP ROLE {name}. {error}"
        ) from None


def _run(connection: Connection, operation: str, statement: sql.Composed) -> None:
    try:
        connection.execute(statement)
    except psycopg.Error as error:
        failure = store_failure(error)
    else:
        return
    raise StoreError(operation, failure)  # Outside, so that no error quotes the statement.


def _hand_over(address: SecretStr, command: Sequence[str]) -> None:
    owner = secret_env_var("database_owner_url")
    try:
        done = subprocess.run(  # noqa: S603 (what the owner typed)
            command,
            input=address.get_secret_value().encode(),
            env={name: value for name, value in os.environ.items() if name != owner},
            timeout=_KEEP_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise NotKeptError(f"the command failed: {type(error).__name__}. {_REMOVED}") from None
    if done.returncode != 0:
        raise NotKeptError(f"the command ended with {done.returncode}. {_REMOVED}")


def main(argv: list[str]) -> int:
    group, name, dashes, *keep = argv if len(argv) >= 4 else ("", "", "", "")
    if group not in GROUPS or not _NAME.fullmatch(name) or dashes != "--":
        sys.stderr.write(f"{__doc__}\nGroups: {', '.join(GROUPS)}\n")
        return 2
    try:
        create_login(require_secret("database_owner_url"), group, name, keep)
    except (ConfigError, StoreError, NotKeptError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 1
    sys.stderr.write(f"The login {name} works and its address is kept.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
