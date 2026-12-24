"""Create a database login for one part of the system, without anybody seeing its password.

    uv run python -m freelancer_agent.store.login <group> <name> | gh secret set ...

The group is one of the roles of the migrations, such as ``fa_drafter``; the login can do
what that role may and nothing else. Its address goes to the standard output, which must
be a pipe to the place where it is kept. Runs as the owner of the database, like the
migrations (secret ``database_owner_url``). To change a password, create a login with
another name, use it, and then remove the old one with ``DROP ROLE``.
"""

from __future__ import annotations

import re
import secrets
import sys
from typing import Final
from urllib.parse import urlsplit, urlunsplit

import psycopg
from psycopg import sql
from pydantic import SecretStr

from freelancer_agent.config import ConfigError, require_secret
from freelancer_agent.store.connection import connect
from freelancer_agent.store.repository import StoreError, store_failure

GROUPS: Final = ("fa_drafter", "fa_approver", "fa_mcp", "fa_maintenance")
# None may look like a group, and ``pg_`` is refused by the server.
_NAME: Final = re.compile(r"(?!fa_|pg_)[a-z][a-z0-9_]{2,40}")


def create_login(owner: SecretStr, group: str, name: str) -> SecretStr:
    """The address of the new login, once it has been used to connect."""
    password = secrets.token_urlsafe(32)
    with connect(owner) as connection:
        try:
            connection.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                    sql.Identifier(name), sql.Literal(password), sql.Identifier(group)
                )
            )
        except psycopg.Error as error:
            failure = store_failure(error)
        else:
            failure = None
    if failure is not None:  # Outside, so that no error quotes the statement.
        raise StoreError("create login", failure)
    parts = urlsplit(owner.get_secret_value())
    host = parts.netloc.rpartition("@")[2]
    address = SecretStr(urlunsplit(parts._replace(netloc=f"{name}:{password}@{host}")))
    connect(address).close()
    return address


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in GROUPS or not _NAME.fullmatch(argv[1]):
        sys.stderr.write(f"{__doc__}\nGroups: {', '.join(GROUPS)}\n")
        return 2
    if sys.stdout.isatty():
        sys.stderr.write("error: send the output to where the address is kept, with a pipe\n")
        return 2
    try:
        address = create_login(require_secret("database_owner_url"), *argv)
    except (ConfigError, StoreError) as error:
        sys.stderr.write(f"error: {error}\n")
        return 1
    sys.stdout.write(address.get_secret_value())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
