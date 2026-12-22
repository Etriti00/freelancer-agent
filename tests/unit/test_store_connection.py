"""Which database URLs are accepted, and what is added to them."""

from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict

from freelancer_agent.config import ConfigError
from freelancer_agent.store.connection import connection_string

NEON = "postgresql://runner:hidden@ep-cool-lake-123.eu-central-1.aws.neon.tech/app"


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_a_remote_server_must_encrypt_and_prove_itself(mode: str) -> None:
    params = conninfo_to_dict(connection_string(f"{NEON}?sslmode={mode}&channel_binding=disable"))
    assert params["sslmode"] == mode
    assert params["channel_binding"] == "require"
    assert (params["user"], params["password"], params["dbname"]) == ("runner", "hidden", "app")
    assert params["connect_timeout"] == "10"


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
