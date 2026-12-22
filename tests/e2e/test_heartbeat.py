"""The dead man ping over real HTTP to a local server."""

from __future__ import annotations

import logging

import pytest
from pydantic import SecretStr

from freelancer_agent.config import ConfigError
from freelancer_agent.runner.heartbeat import Heartbeat
from tests.fixtures.http_stub import StubHttp

SECRET_PATH = "/ping-secret-abc123"  # noqa: S105  # a fake for the stub


def heartbeat(base_url: str, timeout_s: float = 5.0) -> Heartbeat:
    return Heartbeat(SecretStr(base_url + SECRET_PATH), timeout_s=timeout_s)


@pytest.mark.parametrize(
    ("status", "code"),
    [(200, None), (204, None), (302, "http_302"), (404, "http_404"), (500, "http_500")],
)
def test_one_ping_is_sent_and_its_outcome_reported(
    http_stub: StubHttp, status: int, code: str | None
) -> None:
    http_stub.status = status
    http_stub.headers = {"Location": f"{http_stub.base_url}/elsewhere"}
    assert heartbeat(http_stub.base_url).ping() == code
    # One request: nothing is repeated and the redirect is not followed.
    assert [(r.method, r.path) for r in http_stub.requests] == [("GET", SECRET_PATH)]


def test_a_monitor_that_does_not_answer_is_a_code_not_an_error(
    http_stub: StubHttp, closed_url: str
) -> None:
    http_stub.delay_s = 1.0
    assert heartbeat(http_stub.base_url, timeout_s=0.2).ping() == "timeout"
    assert heartbeat(closed_url).ping() == "connect"


def test_proxy_settings_do_not_see_the_url(
    http_stub: StubHttp, closed_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, closed_url)
    assert heartbeat(http_stub.base_url).ping() is None


@pytest.mark.parametrize(
    "base_url",
    [
        "http://example.com",
        "http://127.0.0.1.example.com",
        "ftp://127.0.0.1",
        "https://user:password@example.com",
        "https://user@example.com",
        "https://",
        "https://example.com:port",
        "",
    ],
)
def test_an_unsafe_url_is_refused_up_front_without_showing_it(base_url: str) -> None:
    with pytest.raises(ConfigError) as caught:
        heartbeat(base_url)
    assert SECRET_PATH not in str(caught.value)
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)


@pytest.mark.parametrize("timeout_s", [0.0, -1.0, float("nan"), float("inf")])
def test_an_unusable_timeout_is_refused_up_front(timeout_s: float) -> None:
    with pytest.raises(ConfigError, match="timeout"):
        heartbeat("https://hc.example.com", timeout_s)


def test_an_https_url_is_accepted() -> None:
    heartbeat("https://hc.example.com")


def test_the_url_stays_out_of_logs_and_repr(
    http_stub: StubHttp, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    beat = heartbeat(http_stub.base_url)
    beat.ping()
    assert SECRET_PATH not in caplog.text + repr(beat) + repr(vars(beat))
