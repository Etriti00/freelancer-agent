"""Open the one database connection of a job, with a bound on every wait.

The laptop role can keep a transaction open for as long as it likes (ADR 0004), and
a runner insert for the same project waits for it. Without these limits such a wait
would last until the job is killed. Each operation of the repository is its own
transaction, so the connection is in autocommit mode.
"""

from __future__ import annotations

import math
import os
from contextlib import suppress
from typing import Final, LiteralString

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import TupleRow
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.store.repository import StoreError, store_failure

CONNECT_TIMEOUT_S: Final = 10
LOCK_TIMEOUT_S: Final = 5.0
STATEMENT_TIMEOUT_S: Final = 30.0
# No operation calls another service inside a transaction, so one this old is stuck.
IDLE_IN_TRANSACTION_TIMEOUT_S: Final = 60.0

type ConnParam = str | int | None
type Connection = psycopg.Connection[TupleRow]

# The server's limits end nothing when its answers stop arriving. The kernel drops the
# connection after about a minute without a sign of life.
_KEEPALIVE: Final = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60_000,
}
# Everything else is refused: ``hostaddr`` or ``service``, for example, would connect
# to another server than the one the rules below looked at.
_ALLOWED: Final = frozenset(
    {"host", "port", "user", "password", "dbname", "sslmode", "sslrootcert", "channel_binding"}
)
# libpq takes these from the environment when the URL does not say.
_REDIRECTS: Final = ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE")
_LOCAL: Final = frozenset({"localhost", "127.0.0.1", "::1"})
_ENCRYPTED: Final = frozenset({"require", "verify-ca", "verify-full"})
_SET: Final[LiteralString] = "SELECT set_config(%s, %s, false)"


def connection_string(url: str) -> str:
    """The libpq connection string for ``url``. An error never quotes the URL.

    Refuses a pooled host: a transaction pooler hands each transaction to any server
    connection, so the limits set here would be lost or reach somebody else.
    """
    params: dict[str, ConnParam] = {}
    # Refused below, where the error that quotes the URL is no longer attached.
    with suppress(psycopg.Error):
        params = dict(conninfo_to_dict(url))
    if not params.get("host"):
        raise ConfigError("the database URL is not a valid PostgreSQL URL with a host")
    if not _ALLOWED.issuperset(params):
        raise ConfigError(f"the database URL may only set {', '.join(sorted(_ALLOWED))}")
    if any(name in os.environ for name in _REDIRECTS):
        raise ConfigError(f"unset {', '.join(_REDIRECTS)}: they redirect the connection")
    hosts = str(params["host"]).lower().split(",")
    if any(host.split(".")[0].endswith("-pooler") for host in hosts):
        raise ConfigError("the database URL is the pooled one: use the direct host")
    if not _LOCAL.issuperset(hosts):
        if params.get("sslmode") not in _ENCRYPTED:
            raise ConfigError("the database URL needs sslmode=require or stricter")
        # ``require`` alone encrypts but accepts any server. Channel binding makes the
        # server prove that it knows the password, over this very TLS connection.
        params["channel_binding"] = "require"
    return make_conninfo("", **params, **_KEEPALIVE, connect_timeout=CONNECT_TIMEOUT_S)


def connect(url: SecretStr, *, lock_timeout_s: float = LOCK_TIMEOUT_S) -> Connection:
    """A connection with bounded waits; the caller closes it.

    Raises ``ConfigError`` for an unusable URL and ``StoreError`` when the database
    cannot be reached, neither with the URL or the server's own words.
    """
    # Less than a millisecond would be rounded to 0, which means no limit at all.
    if not (math.isfinite(lock_timeout_s) and 0.001 <= lock_timeout_s <= STATEMENT_TIMEOUT_S):
        raise ValueError("lock_timeout_s must be between 0.001 and the statement timeout")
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
        # By default a schema with the name of the login comes first, and whoever may
        # create one could put tables of their own in front of ours.
        connection.execute(_SET, ("search_path", "public"))
    except psycopg.Error as error:
        if connection is not None:
            connection.close()
        failure = store_failure(error)
    else:
        return connection
    raise StoreError("connect", failure)
