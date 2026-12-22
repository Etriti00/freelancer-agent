"""Which database URLs are accepted, and what is added to them."""

from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.store.connection import connect, connection_string

NEON = "postgresql://runner:hidden@ep-cool-lake-123.eu-central-1.aws.neon.tech/app"


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_a_remote_server_must_encrypt_and_prove_itself(mode: str) -> None:
    params = conninfo_to_dict(connection_string(f"{NEON}?sslmode={mode}&channel_binding=disable"))
    assert params["sslmode"] == mode
    assert params["channel_binding"] == "require"
    assert (params["user"], params["password"], params["dbname"]) == ("runner", "hidden", "app")
    assert params["connect_timeout"] == "10"


@pytest.mark.parametrize("name", ["PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE"])
def test_the_environment_cannot_redirect_the_connection(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "hidden")
    with pytest.raises(ConfigError, match="redirect") as refused:
        connection_string("postgresql://runner:pw@localhost/app")
    assert "hidden" not in str(refused.value)


def test_a_silent_server_is_given_up() -> None:
    params = conninfo_to_dict(connection_string("postgresql://runner:pw@localhost/app"))
    assert {name: params[name] for name in params if name.startswith(("keep", "tcp"))} == {
        "keepalives": "1",
        "keepalives_idle": "30",
        "keepalives_interval": "10",
        "keepalives_count": "3",
        "tcp_user_timeout": "60000",
    }


@pytest.mark.parametrize("limit", [0, -1, 0.0004, 31, float("nan"), float("inf")])
def test_a_lock_limit_that_would_not_limit_is_refused(limit: float) -> None:
    with pytest.raises(ValueError, match="lock_timeout_s"):
        connect(SecretStr("postgresql://runner:pw@localhost:1/app"), lock_timeout_s=limit)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_a_local_server_needs_no_encryption(host: str) -> None:
    params = conninfo_to_dict(connection_string(f"postgresql://runner:hidden@{host}:5433/app"))
    assert "sslmode" not in params
    assert "channel_binding" not in params


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (NEON, "sslmode"),
        (f"{NEON}?sslmode=prefer", "sslmode"),
        (f"{NEON}?sslmode=disable", "sslmode"),
        ("postgresql://runner:hidden@localhost,db.example.com/app", "sslmode"),
        (NEON.replace("-123.", "-123-pooler.") + "?sslmode=require", "pooled"),
        (NEON.replace("-123.", "-123-POOLER.") + "?sslmode=require", "pooled"),
        ("postgresql://runner:hidden@localhost/app?hostaddr=203.0.113.5", "may only set"),
        ("postgresql://runner:hidden@localhost/app?service=hidden", "may only set"),
        ("postgresql://runner:hidden@localhost/app?options=hidden", "may only set"),
        ("postgresql:///app?user=hidden", "with a host"),
        ("postgresql://runner:hidden@db.example.com/app?hidden=1", "with a host"),
        ("mysql://runner:hidden@db.example.com/app", "with a host"),
        ("", "with a host"),
    ],
)
def test_other_urls_are_refused_without_quoting_them(url: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message) as refused:
        connection_string(url)
    assert "hidden" not in str(refused.value)
    assert refused.value.__cause__ is None
    assert refused.value.__context__ is None
