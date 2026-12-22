"""Open the one database connection of a job, with a bound on every wait.

The laptop role can keep a transaction open for as long as it likes (ADR 0004), and
a runner insert for the same project waits for it. Without these limits such a wait
would last until the job is killed. Each operation of the repository is its own
transaction, so the connection is in autocommit mode.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any, Final, LiteralString

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.store.repository import StoreError, store_failure

CONNECT_TIMEOUT_S: Final = 10
LOCK_TIMEOUT_S: Final = 5.0
STATEMENT_TIMEOUT_S: Final = 30.0
# No operation calls another service inside a transaction, so one this old is stuck.
IDLE_IN_TRANSACTION_TIMEOUT_S: Final = 60.0

type Connection = psycopg.Connection[tuple[Any, ...]]

_LOCAL: Final = frozenset({"localhost", "127.0.0.1", "::1"})
_ENCRYPTED: Final = frozenset({"require", "verify-ca", "verify-full"})
_SET: Final[LiteralString] = "SELECT set_config(%s, %s, false)"


def connection_string(url: str) -> str:
    """The libpq connection string for ``url``. Pure; an error never quotes the URL.

    Refuses a pooled host: a transaction pooler hands each transaction to any server
    connection, so the limits set here would be lost or reach somebody else.
    """
    params: dict[str, Any] = {}
    # Refused below, where the error that quotes the URL is no longer attached.
    with suppress(psycopg.Error):
        params = conninfo_to_dict(url)
    if not params.get("host"):
        raise ConfigError("the database URL is not a PostgreSQL URL with a host")
    hosts = str(params["host"]).lower().split(",")
    if any(host.split(".")[0].endswith("-pooler") for host in hosts):
        raise ConfigError("the database URL is the pooled one: use the direct host")
    if not _LOCAL.issuperset(hosts):
        if params.get("sslmode") not in _ENCRYPTED:
            raise ConfigError("the database URL needs sslmode=require or stricter")
        # ``require`` alone encrypts but accepts any server. Channel binding makes the
        # server prove that it knows the password, over this very TLS connection.
        params["channel_binding"] = "require"
    params["connect_timeout"] = CONNECT_TIMEOUT_S
    return make_conninfo(**params)


def connect(url: SecretStr, *, lock_timeout_s: float = LOCK_TIMEOUT_S) -> Connection:
    """A connection with bounded waits; the caller closes it.

    Raises ``ConfigError`` for an unusable URL and ``StoreError`` when the database
    cannot be reached, neither with the URL or the server's own words.
    """
    target = connection_string(url.get_secret_value())
    limits = {
        "lock_timeout": lock_timeout_s,
        "statement_timeout": STATEMENT_TIMEOUT_S,
        "idle_in_transaction_session_timeout": IDLE_IN_TRANSACTION_TIMEOUT_S,
    }
    connection: Connection | None = None
    try:
        connection = psycopg.connect(target, autocommit=True)
        for name, seconds in limits.items():
            connection.execute(_SET, (name, f"{round(seconds * 1000)}ms"))
    except psycopg.Error as error:
        if connection is not None:
            connection.close()
        failure = store_failure(error)
    else:
        return connection
    raise StoreError("connect", failure)
